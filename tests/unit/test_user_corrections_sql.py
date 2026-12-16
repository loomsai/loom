"""Statements of the user-correction plane, run as real SQL on clickhouse-local.

The worklist's `user_contradicted` kind lists a key when some identity's served row still
holds the revision two people contradicted, however many other identities hold the key,
and not when only a rejected or deleted row holds that revision; a row with no stored hash
holds the revisions no hashed row holds when both people corrected them after it was
written, and is listed once. An offer an undecline reopened names when, and one declined
since its last correction is closed; an offer states the memory its newest correction
names."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.memory.app import user_corrections_worklist
from server.memory.domain.worklist import Caller
from server.memory.store import user_corrections as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

SAID = "a" * 64


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012x}"


# (memory_key, agent, content_sha256, status, deleted, memory_id)
MEMORY: list[tuple[str, str, str, str, bool, str]] = [
    # The namespace's own row and claude-code's hold other text; codex's is the revision
    # both people contradicted, and a two-rows-a-key read would leave it out.
    ("package_manager", "-", "c" * 64, "active", False, _id(1)),
    ("package_manager", "claude-code", "d" * 64, "active", False, _id(2)),
    ("package_manager", "codex", SAID, "active", False, _id(3)),
    # A rejected proposal and a deleted row at the contradicted revision serve nothing.
    ("lint_rule", "bot", SAID, "rejected", False, _id(4)),
    ("gone_key", "bot", SAID, "active", True, _id(5)),
]


def _local() -> LocalCH:
    memory = ", ".join(
        f"('o', 'n', '{agent}', '-', '-', '{key}', 'semantic', 'v', 1, '{sha}', '{status}',"
        f" {'now()' if deleted else 'NULL'}, '{memory_id}')"
        for key, agent, sha, status, deleted, memory_id in MEMORY
    )
    corrections = ", ".join(
        f"('o', 'n', 'correction', '{author}', '{key}-{author}', '2026-11-18 10:00:00',"
        f" '{key}', '{SAID}', 1, 1)"
        for key in ("package_manager", "lint_rule", "gone_key")
        for author in ("human:ann", "human:bo")
    )
    return LocalCH(
        ddl("memory"),
        ddl("memory_user_corrections"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, content_sha256, status, tombstoned_at, memory_id)"
        f" VALUES {memory}",
        "INSERT INTO loom.memory_user_corrections (org, namespace, kind, author, event_id,"
        f" observed_at, memory_key, memory_sha256, served, version) VALUES {corrections}",
    )


def test_the_contradicted_revision_is_found_among_every_identity_at_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = _local()
    for module in ("reads", "user_corrections"):
        monkeypatch.setattr(f"server.memory.store.{module}._default_client", lambda: local)
    total, capped, entries = asyncio.run(
        user_corrections_worklist.contradicted_by_users("o", "n", 5, Caller("viewer", "ann"))
    )
    listed: list[dict[str, Any]] = [
        {"key": e.target_key, "agent": e.agent, "ref": e.ref} for e in entries
    ]
    assert (total, capped) == (1, False)
    assert listed == [{"key": "package_manager", "agent": "codex", "ref": _id(3)}]


def test_an_undeclined_offer_is_open_and_names_its_reopening() -> None:
    """Two sessions' corrections of each group, then a decline: the one an undecline
    rewrote (dismissed, at the undecline's version) leaves its group open with that
    version as `reopened`; the live one closes its group."""
    rows = [
        f"('o', 'n', 'correction', 'human:dana', '{group}', '{group}-{sid}', '{sid}',"
        f" '2026-11-0{day} 10:00:00', 'package_manager', 'use pnpm', 0, 1)"
        for group in ("reopened", "declined")
        for sid, day in (("s1", 1), ("s2", 2))
    ] + [
        "('o', 'n', 'decline', 'human:dana', 'reopened', 'd1', '-', '2026-11-03 10:00:00',"
        " 'package_manager', '', 1, 1795000000123456789)",
        "('o', 'n', 'decline', 'human:dana', 'declined', 'd2', '-', '2026-11-03 10:00:00',"
        " 'package_manager', '', 0, 1795000000000000000)",
    ]
    local = LocalCH(
        ddl("memory_user_corrections"),
        "INSERT INTO loom.memory_user_corrections (org, namespace, kind, author, group_key,"
        " event_id, session_id, observed_at, subject, instruction, dismissed, version)"
        f" VALUES {', '.join(rows)}",
    )
    offers = asyncio.run(store.open_offers("o", "n", "human:dana", ch=local))
    assert [(r["group_key"], int(r["n"]), int(r["reopened"])) for r in offers] == [
        ("reopened", 2, 1_795_000_000_123_456_789)
    ]


def test_an_offer_states_the_memory_its_newest_correction_names() -> None:
    """Two sessions' corrections share the group of memory `package_manager`: one names it
    as stating the instruction, the other says it is wrong. The offer takes its stated key
    from its newest correction with the rest of its text, so an offer whose newest
    correction contradicts the memory states none, and an accept never pins that memory."""
    said = {
        # (group, session): (day, memory_key, stated_key, instruction)
        ("now_wrong", "s1"): (1, "", "package_manager", "use pnpm"),
        ("now_wrong", "s2"): (2, "package_manager", "", "use bun, not pnpm"),
        ("now_right", "s1"): (1, "package_manager", "", "use pnpm, not npm"),
        ("now_right", "s2"): (2, "", "package_manager", "use pnpm"),
    }
    rows = [
        f"('o', 'n', 'correction', 'human:dana', '{group}', '{group}-{sid}', '{sid}',"
        f" '2026-11-0{day} 10:00:00', 'package_manager', '{instruction}', '{key}',"
        f" '{stated}', 1)"
        for (group, sid), (day, key, stated, instruction) in said.items()
    ]
    local = LocalCH(
        ddl("memory_user_corrections"),
        "INSERT INTO loom.memory_user_corrections (org, namespace, kind, author, group_key,"
        " event_id, session_id, observed_at, subject, instruction, memory_key, stated_key,"
        f" version) VALUES {', '.join(rows)}",
    )
    offers = asyncio.run(store.open_offers("o", "n", "human:dana", ch=local))
    assert sorted((r["group_key"], r["instruction"], r["stated_key"]) for r in offers) == [
        ("now_right", "use pnpm", "package_manager"),
        ("now_wrong", "use bun, not pnpm", ""),
    ]


def _memory_row(key: str, agent: str, sha: str | None, day: int, memory_id: str) -> str:
    """The INSERT of a served row of `key` written on November `day`. With no `sha` its
    `content_sha256` keeps the column's '0' default."""
    version = int((datetime(2026, 11, day) - datetime(1970, 1, 1)).total_seconds()) * 10**9
    columns = {
        "agent": f"'{agent}'",
        "memory_key": f"'{key}'",
        "version": str(version),
        "memory_id": f"'{memory_id}'",
    }
    if sha is not None:
        columns["content_sha256"] = f"'{sha}'"
    return (
        "INSERT INTO loom.memory (org, namespace, user_id, session_id, memory_type, value,"
        f" status, {', '.join(columns)}) VALUES ('o', 'n', '-', '-', 'semantic', 'v',"
        f" 'active', {', '.join(columns.values())})"
    )


def test_a_served_row_with_no_stored_hash_is_listed_by_when_it_was_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Corrections of a row whose `content_sha256` is unset (the column's '0' default, or
    '') carry the hash of its value, which the row never stores. Ann corrects on the 10th
    and Bo on the 20th: a row written before both is listed, one written between them or
    after both is not. A key's unhashed row is tried once for all the revisions no hashed
    row holds, so it is listed once, waiting since the first of their corrections."""
    replaced = "f" * 64  # codex's revision of `two_revisions` both corrected, since revised
    keys = ("legacy_default", "legacy_empty", "between", "rewritten", "two_revisions")
    said = [
        (key, SAID, author, day)
        for key in keys
        for author, day in (("human:ann", 10), ("human:bo", 20))
    ] + [("two_revisions", replaced, "human:ann", 8), ("two_revisions", replaced, "human:bo", 21)]
    # Kept, so its reads answer datetimes as the driver does.
    local = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_user_corrections"),
        _memory_row("legacy_default", "bot", None, 1, _id(11)),
        _memory_row("legacy_empty", "bot", "", 1, _id(12)),
        _memory_row("between", "bot", "", 15, _id(13)),
        _memory_row("rewritten", "bot", "", 25, _id(14)),
        _memory_row("two_revisions", "-", None, 1, _id(15)),
        _memory_row("two_revisions", "codex", "e" * 64, 22, _id(16)),
        "INSERT INTO loom.memory_user_corrections (org, namespace, kind, author, event_id,"
        " observed_at, memory_key, memory_sha256, served, version) VALUES "
        + ", ".join(
            f"('o', 'n', 'correction', '{author}', '{key}-{sha[0]}-{author}',"
            f" '2026-11-{day:02d} 10:00:00', '{key}', '{sha}', 1, 1)"
            for key, sha, author, day in said
        ),
    )
    for module in ("reads", "user_corrections"):
        monkeypatch.setattr(f"server.memory.store.{module}._default_client", lambda: local)
    total, _, entries = asyncio.run(
        user_corrections_worklist.contradicted_by_users("o", "n", 5, Caller("viewer", "ann"))
    )
    assert total == 3
    assert sorted((e.target_key, e.ref, e.waiting_since) for e in entries) == [
        ("legacy_default", _id(11), datetime(2026, 11, 10, 10)),
        ("legacy_empty", _id(12), datetime(2026, 11, 10, 10)),
        ("two_revisions", _id(15), datetime(2026, 11, 8, 10)),
    ]
