"""`server.core.control_state`: a key changes by compare-and-set on its revision and
incarnation, and a lost one decides again idempotently.

The statements run against a scripted client (what ClickHouse answers to each), the loop
against an in-memory key with the revision and incarnation check a Keeper key has. The same
promises hold on a real Keeper in `tests/integration/test_control_state_live_ch.py`.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Literal

import pytest

from server.core import control_state as cs
from server.core.errors import BackendUnavailableError, OverloadedError


class _Ch:
    """A client that answers each statement as the test scripts, and remembers them."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.raises: Exception | None = None
        self.row: dict[str, Any] | None = None
        self.rows: list[dict[str, Any]] | None = None
        self.prefix_calls: list[tuple[str, dict[str, Any]]] = []
        self.echo_by = False  # the key reads back with the nonce and generation sent last
        self.drops_inserts = False  # an insert is answered and writes no row

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.sent.append((sql, dict(params or {})))
        if self.raises is not None:
            raise self.raises
        if sql.startswith("INSERT") and self.row is None and not self.drops_inserts:
            sent = self.sent[-1][1]  # a server that keeps what it answers
            self.row = {**_row(1), "by": sent["by"], "gen": sent["gen"]}

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if self.row is not None and self.echo_by:
            if not self.sent:
                return None  # the read before the insert: the row is what the insert makes
            sent = self.sent[-1][1]
            return {
                **self.row,
                "by": sent.get("by", self.row["by"]),
                "gen": sent.get("gen", self.row.get("gen", "")),
            }
        return self.row

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.prefix_calls.append((sql, dict(params or {})))
        if self.rows is not None:
            return list(self.rows)
        return [self.row] if self.row else []


def _row(rev: int, by: str = "x", gen: str = "g1", **body: Any) -> dict[str, Any]:
    return {"key": "f:k", "rev": rev, "by": by, "gen": gen, "body": json.dumps(body)}


async def test_a_create_that_finds_the_key_is_false_and_any_other_error_is_raised() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    assert await state.create("f:k", {"n": 0}) == 1
    ch.raises = RuntimeError("Transaction failed (Node exists): Op #0")
    assert await state.create("f:k", {"n": 0}) is False
    ch.raises = RuntimeError("connection reset")
    ch.row = None
    with pytest.raises(RuntimeError):
        await state.create("f:k", {"n": 0})


async def test_a_node_exists_reads_back_its_own_nonce_and_not_someone_elses() -> None:
    """The driver's retry of an insert whose first answer was lost sees `Node exists`; its own
    `(rev, by, gen)` answers True, another writer's key answers False."""
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.raises, ch.row, ch.echo_by = RuntimeError("Node exists"), _row(1), True
    assert await state.create("f:k", {"n": 0}) == 1
    ch.echo_by = False
    assert await state.create("f:k", {"n": 0}) is False


async def test_a_create_whose_insert_is_answered_without_a_row_written_raises() -> None:
    ch = _Ch()
    ch.drops_inserts = True
    with pytest.raises(BackendUnavailableError):
        await cs.KeeperControlState(ch).create("f:k", {"n": 0})


async def test_a_create_whose_answer_was_lost_reads_back_as_ours_when_its_nonce_is() -> None:
    ch = _Ch()
    ch.raises, ch.row, ch.echo_by = RuntimeError("timeout"), _row(1), True
    assert await cs.KeeperControlState(ch).create("f:k", {"n": 0}) == 1


async def test_a_lost_insert_retry_under_mutate_creates_the_key_once() -> None:
    class _Retried(_Ch):
        def __init__(self) -> None:
            super().__init__()
            self.attempted = False

        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            self.sent.append((sql, dict(params or {})))
            self.attempted = True
            raise RuntimeError("Transaction failed (Node exists): Op #0")

        async def query_one(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> dict[str, Any] | None:
            if not self.attempted:
                return None
            _, sent = self.sent[-1]
            return {**_row(1), "by": sent["by"], "gen": sent["gen"]}

    ch = _Retried()
    state = cs.KeeperControlState(ch)
    decided = 0

    async def create(cur: cs.Versioned | None) -> cs.Change[str]:
        nonlocal decided
        decided += 1
        assert cur is None
        return cs.write({"n": 0}, "created")

    assert await cs.mutate(state, "f:k", create) == cs.Done("created", 1)
    assert decided == 1 and len(ch.sent) == 1, "one decision and one insert: the retry owns the key"


async def test_a_write_lands_only_when_the_key_reads_back_at_the_next_revision_with_its_nonce() -> (
    None
):
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row, ch.echo_by = _row(4), True
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is True, "rev 3 -> 4 by this write"
    assert ch.sent[-1][1]["gen"] == "g1"
    ch.echo_by = False  # another writer's nonce at the same revision: this write lost
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is False
    ch.row = _row(9)  # the key moved well past: ours may have landed and been replaced; not landed
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is False
    assert "keeper_map_strict_mode = 1" in ch.sent[0][0] and "rev = {rev:UInt64}" in ch.sent[0][0]
    assert "gen = {gen:String}" in ch.sent[0][0]


async def test_a_stale_write_against_a_recreated_key_is_refused() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row = _row(1, gen="new-incarnation")
    assert await state.cas("f:k", 1, "old-incarnation", {"n": 1}) is False
    assert ch.sent[-1][1]["gen"] == "old-incarnation"


async def test_a_lost_race_is_an_answer_and_a_lost_answer_is_read_back() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.raises, ch.row = RuntimeError("KEEPER_EXCEPTION: Bad version"), _row(5)
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is False
    ch.raises, ch.row, ch.echo_by = RuntimeError("timeout"), _row(4), True
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is True
    ch.echo_by = False
    with pytest.raises(RuntimeError):
        await state.cas("f:k", 3, "g1", {"n": 1})


async def test_a_delete_is_done_when_the_key_is_gone_whoever_deleted_it() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row = None
    assert await state.delete_if("f:k", 2, "g1") is True
    ch.row = _row(3)
    assert await state.delete_if("f:k", 2, "g1") is False
    ch.raises = RuntimeError("Bad version")
    assert await state.delete_if("f:k", 2, "g1") is False


async def test_a_stale_delete_against_a_recreated_key_is_refused() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row = _row(1, gen="new-incarnation")
    assert await state.delete_if("f:k", 1, "old-incarnation") is False
    assert ch.sent[-1][1]["gen"] == "old-incarnation"


class _Keys:
    """A key with the revision and incarnation check of Keeper, for the loop."""

    def __init__(self, lose: int = 0) -> None:
        self.value: tuple[int, str, dict[str, Any]] | None = None
        self.lose, self.sends = lose, 0

    async def read(self, key: str) -> cs.Versioned | None:
        if self.value is None:
            return None
        return cs.Versioned(key, self.value[0], self.value[1], "w", self.value[2])

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        self.sends += 1
        if self.value is not None:
            return False
        self.value = (1, "g0", body)
        return 1

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        self.sends += 1
        if self.lose:
            self.lose -= 1
            assert self.value is not None
            r, g, b = self.value
            self.value = (r + 1, g, {**b, "other": True})  # a writer wins
            return False
        assert self.value is not None and self.value[0] == rev and self.value[1] == gen
        self.value = (rev + 1, gen, body)
        return True


async def test_a_change_creates_a_key_that_is_not_there_then_changes_it_by_revision() -> None:
    keys = _Keys()

    async def add(cur: cs.Versioned | None) -> cs.Change[int]:
        n = 0 if cur is None else cur.body["n"]
        return cs.write({"n": n + 1}, n)

    assert (await cs.mutate(keys, "f:k", add)) == cs.Done(0, 1)
    assert (await cs.mutate(keys, "f:k", add)) == cs.Done(1, 2)
    assert keys.value == (2, "g0", {"n": 2})


async def test_a_write_that_lost_decides_again_from_what_the_winner_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "PAUSE_S", 0.0)
    keys = _Keys(lose=2)
    keys.value = (1, "g0", {"n": 0})
    seen: list[dict[str, Any]] = []
    sent: list[int] = []

    async def add(cur: cs.Versioned | None) -> cs.Change[None]:
        assert cur is not None
        seen.append(dict(cur.body))
        return cs.write({**cur.body, "n": cur.body["n"] + 1}, None)

    done = await cs.mutate(keys, "f:k", add, before_write=lambda: sent.append(1))
    assert len(seen) == 3 and "other" not in seen[0] and seen[2]["other"] is True
    assert sent == [1, 1, 1], "told before every write that may land"
    assert done.rev == keys.value[0] and keys.value[2]["n"] == 1


async def test_a_third_writer_superseding_a_landed_write_re_decides_to_one_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The compare-and-set can land and a third writer replace it before the read-back; the
    decision runs again on a state that already holds its effect and writes nothing."""
    monkeypatch.setattr(cs, "PAUSE_S", 0.0)

    class _Superseded:
        def __init__(self) -> None:
            self.rev, self.gen, self.body = 1, "g0", {"n": 0}
            self.cas_sends = 0

        async def read(self, key: str) -> cs.Versioned | None:
            return cs.Versioned(key, self.rev, self.gen, "w", dict(self.body))

        async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
            raise AssertionError("the key exists")

        async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
            self.cas_sends += 1
            assert (rev, gen) == (self.rev, self.gen)
            self.rev += 1
            self.body = body  # this write landed
            self.rev += 1
            self.body = {**body, "third": True}  # a third writer replaced it before read-back
            return False

    keys = _Superseded()
    applies = 0

    async def apply_once(cur: cs.Versioned | None) -> cs.Change[str]:
        nonlocal applies
        assert cur is not None
        if cur.body.get("applied") is True:
            return cs.keep("applied")
        applies += 1
        return cs.write({**cur.body, "applied": True}, "applied")

    done = await cs.mutate(keys, "f:k", apply_once)
    assert done == cs.Done("applied", 3)
    assert applies == 1 and keys.cas_sends == 1
    assert keys.body == {"n": 0, "applied": True, "third": True}


async def test_a_decision_that_writes_nothing_sends_nothing_and_reports_the_revision() -> None:
    keys = _Keys()
    keys.value = (7, "g0", {"n": 3})

    async def already(cur: cs.Versioned | None) -> cs.Change[str]:
        return cs.keep("done already")

    assert await cs.mutate(keys, "f:k", already) == cs.Done("done already", 7)
    assert keys.sends == 0


async def test_a_key_that_keeps_moving_is_overloaded_not_looped_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "PAUSE_S", 0.0)
    keys = _Keys(lose=10**6)
    keys.value = (1, "g0", {"n": 0})

    async def add(cur: cs.Versioned | None) -> cs.Change[None]:
        return cs.write({"n": 1}, None)

    with pytest.raises(OverloadedError):
        await cs.mutate(keys, "f:k", add)
    assert keys.sends == cs.ATTEMPTS


async def test_a_create_reads_back_its_gen_after_a_later_cas_advanced_the_rev() -> None:
    ch = _Ch()
    ch.raises, ch.row, ch.echo_by = RuntimeError("timeout"), _row(6, by="later-writer"), True
    assert await cs.KeeperControlState(ch).create("f:k", {"n": 0}) == 1


async def test_mutate_treats_an_equal_body_as_a_no_op(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = _Keys()
    keys.value = (7, "g0", {"n": 3})

    async def same(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is not None
        return cs.write({"n": 3}, "same")

    assert await cs.mutate(keys, "f:k", same) == cs.Done("same", 7)
    assert keys.sends == 0


async def test_mutate_stores_a_nested_edit_and_its_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision that shallow-copies the body and edits a nested object writes a new body
    at the next revision; the baseline it is compared against is the body as read."""

    class _Fresh:
        def __init__(self) -> None:
            self.rev, self.gen, self.body = 1, "g0", {"nested": {"ready": False}}

        async def read(self, key: str) -> cs.Versioned | None:
            return cs.Versioned(key, self.rev, self.gen, "w", json.loads(json.dumps(self.body)))

        async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
            raise AssertionError("the key exists")

        async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
            assert (rev, gen) == (self.rev, self.gen)
            self.rev += 1
            self.body = json.loads(json.dumps(body))
            return True

    keys = _Fresh()

    async def mark_ready(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is not None
        body = dict(cur.body)
        body["nested"]["ready"] = True
        return cs.write(body, "ok")

    done = await cs.mutate(keys, "f:k", mark_ready)
    assert done == cs.Done("ok", 2)
    assert (keys.rev, keys.body) == (2, {"nested": {"ready": True}})


async def test_a_delete_whose_answer_was_lost_reads_back_as_gone() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.raises, ch.row = RuntimeError("timeout"), None
    assert await state.delete_if("f:k", 2, "g1") is True
    ch.raises, ch.row = RuntimeError("timeout"), _row(2)
    with pytest.raises(RuntimeError):
        await state.delete_if("f:k", 2, "g1")


def _jsonb_read(value: Any) -> Any:
    """A body as Postgres jsonb renders it: a number with no fraction reads back as an
    integer (`1e20` -> 100000000000000000000), a fraction keeps its scale (`1.0` stays a
    float), a floating zero has no sign (`-0.0` -> `0.0`), and a boolean stays a boolean."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if value == 0:
            return 0.0
        text = format(Decimal(str(value)), "f")
        return float(text) if "." in text else int(text)
    if isinstance(value, dict):
        return {k: _jsonb_read(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonb_read(v) for v in value]
    return value


_TRICKY_NUMBERS: list[tuple[str, dict[str, Any]]] = [
    ("negative_zero", {"n": -0.0}),
    ("exponent_integral", {"n": 1e20}),
    ("unit_float", {"n": 1.0}),
    ("large_integer", {"n": 2**53 + 1}),
    ("small_fraction", {"n": 1e-7}),
    ("extreme_integral", {"n": 1e308}),
    ("subnormal", {"n": 5e-324}),
    ("large_float", {"n": float(2**53 + 2)}),
    ("negative_zero_integer", {"n": -0}),
    ("booleans_in_list", {"xs": [True, 1, False, 0, 1.0, 0.0]}),
    (
        "nested",
        {
            "m": {"xs": [-0.0, 1e20, 1.0, 2**53 + 1, 1e-7]},
            "k": [{"n": -0.0}, {"n": 1e20}],
        },
    ),
]


async def test_mutate_detects_a_json_type_change_as_a_real_write() -> None:
    for old, new in ((1, True), (True, 1.0), (1.0, 1)):
        keys = _Keys()
        keys.value = (7, "g0", {"n": old})

        async def retype(cur: cs.Versioned | None, new: Any = new) -> cs.Change[str]:
            assert cur is not None
            return cs.write({"n": new}, "changed")

        assert await cs.mutate(keys, "f:k", retype) == cs.Done("changed", 8)
        assert keys.sends == 1, f"{old!r} -> {new!r}"


async def test_mutate_reports_the_written_revision_when_a_later_write_advanced_the_key() -> None:
    class _Developed:
        def __init__(self) -> None:
            self.reads = 0

        async def read(self, key: str) -> cs.Versioned | None:
            self.reads += 1
            if self.reads == 1:
                return None
            return cs.Versioned(key, 9, "g2", "later", {"n": 9})

        async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
            return 3

        async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
            raise AssertionError("no cas")

    keys = _Developed()

    async def revive(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is None
        return cs.write({"n": 1}, "revived")

    assert await cs.mutate(keys, "f:k", revive) == cs.Done("revived", 3)
    assert keys.reads == 1, "the confirmed create is answered without a second read"


async def test_mutate_keeps_a_confirmed_create_when_a_followup_read_would_fail() -> None:
    class _ReadFailsAfterCreate:
        def __init__(self) -> None:
            self.created = False

        async def read(self, key: str) -> cs.Versioned | None:
            if not self.created:
                return None
            raise RuntimeError("connection reset")

        async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
            self.created = True
            return 4

        async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
            raise AssertionError("no cas")

    keys = _ReadFailsAfterCreate()

    async def revive(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is None
        return cs.write({"n": 1}, "revived")

    assert await cs.mutate(keys, "f:k", revive) == cs.Done("revived", 4)


async def test_pg_control_state_cas_and_delete_are_refused_past_the_write_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg_control_state, write_deadline
    from server.core.errors import RequestDeadlineError
    from server.core.pg_control_state import PgControlState

    calls: list[str] = []

    async def fetchrow(sql: str, *args: Any) -> Any:
        calls.append(sql)
        return None

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
    state = PgControlState()
    with pytest.raises(RequestDeadlineError):
        await state.cas("f:k", 1, "g1", {"n": 1})
    with pytest.raises(RequestDeadlineError):
        await state.delete_if("f:k", 1, "g1")
    assert calls == []


async def test_keeper_cas_and_delete_are_refused_past_the_write_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`KeeperControlState.cas` and `delete_if` check the write deadline before their
    `ALTER … UPDATE`, as `PgControlState` and the Keeper revive do: past the deadline a
    ClickHouse-authority request must not change or tombstone a live document."""
    from server.core import write_deadline
    from server.core.errors import RequestDeadlineError

    ch = _Ch()
    ch.row, ch.echo_by = _row(2), True
    state = cs.KeeperControlState(ch)
    monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
    with pytest.raises(RequestDeadlineError):
        await state.cas("f:k", 1, "g1", {"n": 1})
    with pytest.raises(RequestDeadlineError):
        await state.delete_if("f:k", 1, "g1")
    assert ch.sent == [], "no UPDATE and no TOMBSTONE_UPDATE after the write deadline passed"
    monkeypatch.setattr(write_deadline, "left_s", lambda: 100.0)
    assert await state.cas("f:k", 1, "g1", {"n": 1}) is True, "a write before the deadline lands"
    ch.row = None
    assert await state.delete_if("f:k", 2, "g1") is True, "a delete before the deadline lands"


async def test_keeper_create_is_refused_past_the_write_deadline_before_its_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4984195980: `create` checks the write deadline before its first statement, as
    `cas`, `delete_if` and `_revive` do: a create past the deadline sends nothing."""
    from server.core import write_deadline
    from server.core.errors import RequestDeadlineError

    ch = _Ch()
    state = cs.KeeperControlState(ch)
    monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
    with pytest.raises(RequestDeadlineError):
        await state.create("f:k", {"n": 1})
    assert ch.sent == [], "an INSERT went out after the write deadline passed"
    monkeypatch.setattr(write_deadline, "left_s", lambda: 100.0)
    assert await state.create("f:k", {"n": 1}) == 1, "a create before the deadline lands"


def test_the_keeper_insert_turns_off_the_servers_keeper_retry() -> None:
    """A server-side retry of a landed create would answer `Node exists`, which `create` reads
    as a key that was already there; the insert must reach Keeper once per client attempt."""
    assert "insert_keeper_max_retries = 0" in cs.INSERT
