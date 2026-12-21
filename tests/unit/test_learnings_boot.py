"""The one-time step `learnings_copied` (server/memory/app/learnings_boot.py), which copies
the learnings queue a ClickHouse-only build left: under the Postgres authority each page of
the step copies a page of namespaces, each a page of rows at a time under the org's
definition lock held shared, and returns the last namespace as its cursor. The Postgres
statements of the copy and of a copied candidate's redaction are checked here against a
connection that records them; what they do to rows is in
tests/integration/test_learnings_boot.py."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest

from server import boot
from server.core import pg
from server.core.ch import sequential_reads_active
from server.erasure.domain.scopes import Unfinished
from server.memory.app import learnings_boot
from server.memory.store import learnings as learnings_repo
from server.memory.store import learnings_copies, pg_learnings

T0 = datetime(2026, 1, 5, 9, 0, 0)
CID = "00000000-0000-0000-0000-0000000000c1"


class _World:
    """The ClickHouse learnings rows by namespace, and each step of the copy in `log`."""

    def __init__(self) -> None:
        self.supporters: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.candidates: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.log: list[str] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    """The copy's reads and writes over `_World`, with pages of two."""
    w = _World()

    @asynccontextmanager
    async def copy_page(org: str) -> AsyncIterator[None]:
        w.log.append(f"begin, lock {org} shared")
        yield None
        w.log.append("commit")

    def copier(kind: str) -> Any:
        async def copy(conn: Any, org: str, ns: str, rows: list[Any], dropped: Any) -> int:
            w.log.append(f"copy {len(rows)} {kind} of {org}/{ns}")
            return len(rows)

        return copy

    async def namespaces(after: Any, *, ch: Any = None) -> list[tuple[str, str]]:
        names = sorted((_hex(o), _hex(n)) for o, n in {*w.supporters, *w.candidates})
        return [n for n in names if after is None or n > after][: learnings_copies.NAMESPACES_PAGE]

    async def supporters(org: str, ns: str, after: Any, *, ch: Any = None) -> list[Any]:
        rows = w.supporters.get((org, ns), [])
        past = [r for r in rows if after is None or learnings_copies.supporter_key(r) > after]
        return past[: learnings_copies.SUPPORTERS_PAGE]

    async def candidates(org: str, ns: str, after: Any, *, ch: Any = None) -> list[Any]:
        rows = w.candidates.get((org, ns), [])
        past = [r for r in rows if after is None or r["candidate_id"] > after]
        return past[: learnings_copies.CANDIDATES_PAGE]

    monkeypatch.setattr(pg_learnings, "copy_page", copy_page)
    monkeypatch.setattr(pg_learnings, "copy_supporters", copier("supporters"))
    monkeypatch.setattr(pg_learnings, "copy_candidates", copier("candidates"))
    monkeypatch.setattr(learnings_copies, "namespaces", namespaces)
    monkeypatch.setattr(learnings_copies, "supporters", supporters)
    monkeypatch.setattr(learnings_copies, "candidates", candidates)
    for page in ("NAMESPACES_PAGE", "SUPPORTERS_PAGE", "CANDIDATES_PAGE"):
        monkeypatch.setattr(learnings_copies, page, 2)
    return w


def _hex(text: str) -> str:
    """`text` as ClickHouse's `hex()` reads it."""
    return text.encode().hex().upper()


def _supporters(n: int) -> list[dict[str, Any]]:
    return [
        {"candidate_id": CID, "user_hex": _hex(f"u{i}"), "session_hex": _hex("s")} for i in range(n)
    ]


def _candidates(n: int) -> list[dict[str, Any]]:
    return [{"candidate_id": f"00000000-0000-0000-0000-00000000000{i}"} for i in range(n)]


async def _pages(after: Any = None) -> list[Any]:
    """The step as the boot makes it, its pages run from `after` as `mode_steps.run_once`
    runs them: the cursor each page returned, through JSON as Postgres stores it."""
    step = boot.MODE_STEPS[learnings_boot.STEP](object(), Unfinished())
    cursors = []
    while True:
        page = await step.page(after)
        assert page.insert is None
        cursors.append(page.last)
        if page.last is None:
            return cursors
        after = json.loads(json.dumps(page.last))


def _copied(org: str, ns: str, supporters: list[int], candidates: list[int]) -> list[str]:
    """The log of a namespace's copy: one transaction per page of each kind."""
    lines = []
    for kind, pages in (("supporters", supporters), ("candidates", candidates)):
        for n in pages:
            lines += [f"begin, lock {org} shared", f"copy {n} {kind} of {org}/{ns}", "commit"]
    return lines


def test_each_page_copies_a_page_of_namespaces_and_returns_the_last_as_its_cursor(
    world: _World,
) -> None:
    world.supporters = {("o", "a"): _supporters(3)}
    world.candidates = {
        ("o", "a"): _candidates(2),
        ("o", "b"): _candidates(1),
        ("o", "c"): _candidates(1),
    }
    assert asyncio.run(_pages()) == [[_hex("o"), _hex("b")], None]
    assert world.log == [
        # The supporters first, a full page and then the rest; a full page of candidates
        # reads one more, empty.
        *_copied("o", "a", supporters=[2, 1], candidates=[2, 0]),
        *_copied("o", "b", supporters=[0], candidates=[1]),
        # The second page holds one namespace: the last.
        *_copied("o", "c", supporters=[0], candidates=[1]),
    ]


def test_a_boot_cut_short_goes_on_from_its_cursor(world: _World) -> None:
    world.candidates = {("o", n): _candidates(1) for n in "abc"}
    assert asyncio.run(_pages([_hex("o"), _hex("b")])) == [None]
    assert world.log == _copied("o", "c", supporters=[0], candidates=[1])


def test_a_name_postgres_cannot_store_is_skipped_and_counted(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    world.candidates = {("o", "bad\x00name"): _candidates(1), ("o", "c"): _candidates(1)}
    with caplog.at_level(logging.WARNING, logger="loom.memory.learnings_boot"):
        asyncio.run(_pages())
    assert world.log == _copied("o", "c", supporters=[0], candidates=[1])
    assert "org/namespace skipped 1" in caplog.text
    assert "bad" not in caplog.text


# --- the ClickHouse reads -----------------------------------------------------------------


class _Reads:
    """A ClickHouse client that records each read and whether it was sequentially
    consistent, and answers `rows`."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.sent: list[tuple[str, dict[str, Any], bool]] = []
        self.rows = rows or []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sent.append((sql, dict(params or {}), sequential_reads_active()))
        return [dict(r) for r in self.rows]


def test_the_listing_and_every_page_read_are_sequentially_consistent() -> None:
    """Fails when a read may miss what a lagging replica has not fetched: the copy runs
    once, so a namespace or a row it misses is never copied, and a page that missed an
    erasure's ClickHouse delete would copy the row back."""
    reads: Any = _Reads()

    async def run() -> None:
        await learnings_copies.namespaces(None, ch=reads)
        await learnings_copies.namespaces(("o", "a"), ch=reads)
        await learnings_copies.supporters("o", "a", None, ch=reads)
        await learnings_copies.supporters("o", "a", (CID, "u1", "s1"), ch=reads)
        await learnings_copies.candidates("o", "a", None, ch=reads)
        await learnings_copies.candidates("o", "a", CID, ch=reads)

    asyncio.run(run())
    assert [seq for _, _, seq in reads.sent] == [True] * 6
    listing, past, first, later, candidates, more = reads.sent
    assert "loom.learnings_queue" in listing[0] and "loom.learnings_supporters" in listing[0]
    # Each page starts past the last key as ClickHouse stores it, not as the driver decoded
    # it: a name that is not UTF-8 arrives as the hex of its bytes.
    assert "hex(org) AS org_hex" in listing[0]
    assert "org > unhex({a0:String})" in past[0] and past[1]["a0"] == "o"
    # One supporter row per key, the earliest by time; the page after a key starts past it.
    assert "GROUP BY candidate_id, user_id, session_id" in first[0]
    assert "argMin((asked, said), created_at)" in first[0]
    assert "hex(user_id) AS user_hex" in first[0]
    # Other text that is not UTF-8 reads as a NUL, which the copy stores blank and counts.
    assert "if(NOT isValidUTF8(q.1), '\\0', q.1) AS asked" in first[0]
    assert "{a0:UUID}" in later[0] and "user_id > unhex({a1:String})" in later[0]
    assert later[1]["a2"] == "s1"
    assert "loom.learnings_queue FINAL" in candidates[0] and "a0" not in candidates[1]
    assert "if(NOT isValidUTF8(rationale), '\\0', rationale) AS rationale" in candidates[0]
    assert "arrayMap(s -> if(NOT isValidUTF8(s), '\\0', s), supporters)" in candidates[0]
    assert more[1]["a0"] == CID


def test_a_key_is_read_as_its_bytes_and_one_postgres_cannot_store_reads_none() -> None:
    """Fails when a supporter's key is decoded by the driver, which hands bytes that are not
    UTF-8 over as their hex: the next page would start at the wrong key, and Postgres would
    store the hex."""
    page = [
        {"candidate_id": CID, "user_hex": "7532FF", "session_hex": _hex("s1")},
        {"candidate_id": CID, "user_hex": _hex("u3"), "session_hex": _hex("s\x00")},
        {"candidate_id": CID, "user_hex": _hex("ü"), "session_hex": ""},
    ]
    rows = asyncio.run(learnings_copies.supporters("o", "a", None, ch=_Reads(page)))
    assert [(r["user_id"], r["session_id"]) for r in rows] == [
        (None, "s1"),
        ("u3", None),
        ("ü", ""),
    ]
    assert learnings_copies.supporter_key(rows[0]) == (CID, "7532FF", _hex("s1"))


# --- the copy's Postgres statements ---------------------------------------------------------


class _Conn:
    """A Postgres session: each statement and its arguments, answers by a part of it."""

    def __init__(self, answers: dict[str, Any] | None = None) -> None:
        self.sent: list[tuple[str, Any]] = []
        self.answers = answers or {}

    def _answer(self, sql: str) -> Any:
        return next((v for part, v in self.answers.items() if part in sql), None)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        self.sent.append(("BEGIN", ()))
        yield
        self.sent.append(("COMMIT", ()))

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append((sql, args))
        return "OK"

    async def executemany(self, sql: str, rows: list[Any]) -> None:
        self.sent.append((sql, rows))

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.sent.append((sql, args))
        return list(self._answer(sql) or [])

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.sent.append((sql, args))
        return self._answer(sql)


def _supporter(user: str | None, **cols: Any) -> dict[str, Any]:
    return {
        "candidate_id": CID,
        "user_id": user,
        "session_id": "s1",
        "created_at": T0,
        "agent": "bot",
        "actor": "w1",
        "confidence": 0.5,
        "asked": "asked",
        "said": "said",
        **cols,
    }


def _candidate(cid: str, **cols: Any) -> dict[str, Any]:
    return {
        "candidate_id": cid,
        "memory_key": "rule/escalate",
        "memory_type": "semantic",
        "proposed_value": '"Escalate refunds."',
        "supporter_count": 0,
        "confidence_avg": 0.0,
        "supporters": [],
        "rationale": "",
        "status": "pending",
        "proposed_at": T0,
        "decided_at": None,
        "decided_by": "",
        "decision_reason": "",
        "version": 3,
        "source_kind": "assistant_turn",
        "seeded_from_msg_id": None,
        "seeded_from_thread_id": None,
        "agent": "bot",
        "source_resource_id": "",
        "evidence": "",
        **cols,
    }


def test_a_page_is_one_transaction_holding_the_orgs_definition_lock_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "idle_across_ch_read_ms", lambda: 1234)
    conn = _Conn()

    @asynccontextmanager
    async def transaction() -> AsyncIterator[_Conn]:
        async with conn.transaction():
            yield conn

    monkeypatch.setattr(pg, "transaction", transaction)

    async def run() -> None:
        async with pg_learnings.copy_page("o") as page:
            page.sent.append(("READ", ()))

    asyncio.run(run())
    assert conn.sent == [
        ("BEGIN", ()),
        ("SET LOCAL idle_in_transaction_session_timeout = 1234", ()),
        (f"SELECT pg_advisory_xact_lock_shared({pg.DEFINITION_LOCK_KEY})", ("o",)),
        ("READ", ()),
        ("COMMIT", ()),
    ]


def test_a_supporter_postgres_cannot_store_is_skipped_or_blanked_and_counted() -> None:
    conn, dropped = _Conn(), Counter[str]()
    rows = [
        _supporter("u1", asked="a NUL \x00 in it"),
        _supporter(None),  # a user id Postgres cannot store
        _supporter("u2", session_id="s2"),
    ]
    assert asyncio.run(pg_learnings.copy_supporters(conn, "o", "n", rows, dropped)) == 2
    ((sql, values),) = conn.sent
    assert sql == pg_learnings._INSERT_SUPPORTER and "DO NOTHING" in sql
    assert [v[4] for v in values] == ["u1", "u2"]
    assert values[0][8] == "" and values[1][8] == "asked"
    assert values[0][:4] == ["o", "n", "bot", CID]
    assert dropped == {
        "learning_supporters.asked blanked": 1,
        "learning_supporters.user_id skipped": 1,
    }


def test_an_unbacked_rule_is_left_while_pending_and_copied_blank_once_decided() -> None:
    """Two assistant rules no supporter row backs, one pending and one decided, a backed
    rule and a curator draft: the pending one is not copied, the decided one is blanked at
    the next version, and every row written is marked copied with its counters set from
    its supporter rows."""
    pending, decided, backed, draft = (f"00000000-0000-0000-0000-0000000000a{i}" for i in range(4))
    conn = _Conn({"FROM unnest($3::uuid[]) AS c": [{"cid": backed}]})
    rows = [
        _candidate(pending),
        _candidate(decided, status="rejected"),
        _candidate(backed, rationale="a NUL \x00"),
        _candidate(draft, source_kind="curator_draft", memory_key="definition/x"),
    ]
    dropped = Counter[str]()
    assert asyncio.run(pg_learnings.copy_candidates(conn, "o", "n", rows, dropped)) == 3
    probe, (upsert, values), (marked, marked_args) = conn.sent
    assert probe[1] == ("o", "n", sorted([pending, decided, backed]))
    assert upsert == pg_learnings.UPSERT
    assert "WHERE learning_candidates.version < EXCLUDED.version" in upsert
    columns = list(pg_learnings._COLUMNS)
    written = {v[columns.index("candidate_id")]: v for v in values}
    assert set(written) == {decided, backed, draft}
    blanked = written[decided]
    assert blanked[columns.index("proposed_value")] == ""
    assert blanked[columns.index("version")] == 4
    assert written[backed][columns.index("proposed_value")] == '"Escalate refunds."'
    assert written[backed][columns.index("rationale")] == ""
    assert marked == pg_learnings._COPIED and "copied_at = now()" in marked
    assert marked_args == ("o", "n", [decided, backed, draft])
    assert dropped == {"learning_candidates.rationale blanked": 1}


# --- a copied candidate's redaction ---------------------------------------------------------


class _Scrubs:
    """Both stores of a redaction's blank: the statements in order, ClickHouse failing
    while `ch_down`."""

    def __init__(self, copied: bool) -> None:
        self.copied = copied
        self.ch_down = False
        self.sent: list[str] = []

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        if self.ch_down:
            raise ConnectionError("ClickHouse is unreachable")
        self.sent.append(sql.split(" SET")[0].split(" UPDATE")[0] + " (ClickHouse)")


@pytest.fixture
def scrubs(monkeypatch: pytest.MonkeyPatch) -> Any:
    def make(copied: bool) -> _Scrubs:
        s = _Scrubs(copied)

        async def copied_read(org: str, ns: str, cid: str) -> bool:
            return s.copied

        async def scrub(org: str, ns: str, cid: str) -> None:
            s.sent.append("UPDATE loom.learning_candidates (Postgres)")

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(learnings_repo, "_default_client", lambda: s)
        monkeypatch.setattr(pg_learnings, "copied", copied_read)
        monkeypatch.setattr(pg_learnings, "scrub_private_candidate", scrub)
        return s

    return make


def test_a_copied_candidates_redaction_blanks_clickhouse_first_and_retries_both(
    scrubs: Any,
) -> None:
    s = scrubs(copied=True)
    s.ch_down = True
    with pytest.raises(ConnectionError):
        asyncio.run(learnings_repo.scrub_private_candidate("o", "n", CID))
    # The Postgres row still holds the text, so the retry finds the candidate again.
    assert s.sent == []
    s.ch_down = False
    asyncio.run(learnings_repo.scrub_private_candidate("o", "n", CID))
    assert s.sent == [
        "ALTER TABLE loom.learnings_queue (ClickHouse)",
        "UPDATE loom.learning_candidates (Postgres)",
    ]


def test_a_candidate_written_under_postgres_sends_clickhouse_nothing(scrubs: Any) -> None:
    s = scrubs(copied=False)
    s.ch_down = True
    asyncio.run(learnings_repo.scrub_private_candidate("o", "n", CID))
    assert s.sent == ["UPDATE loom.learning_candidates (Postgres)"]


def test_the_copied_read_is_one_primary_key_read_of_a_private_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(sql: str, *args: Any) -> Any:
        seen.append((sql, args))
        return True

    monkeypatch.setattr(pg, "fetchval", fetchval)
    assert asyncio.run(pg_learnings.copied("o", "n", CID)) is True
    ((sql, args),) = seen
    assert "copied_at IS NOT NULL" in sql and args == ("o", "n", CID)
    assert "candidate_id = $3" in sql and pg_learnings.PRIVATE_KINDS_SQL in sql
