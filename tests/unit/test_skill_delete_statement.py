"""The one statement that removes rows of `loom.skills`, as text and on clickhouse-local.

`remove_below` is an `ALTER TABLE ... DELETE` nobody waits for, and `removal_unfinished`
finds it in `system.mutations` by the tag its command carries. These tests fail when
the statement is a `DELETE FROM`, waits for the mutation or formats a value into its
text, when it removes a row at or above the `delete` row, an `archive` or `delete` row
of a revision delete, or a row of another skill, namespace or org, and when the tag
does not reach the mutation's command, so a repeat would start a second mutation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.identity.domain.skill_delete import REVISION_ACTS
from server.identity.store import skills as repo
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG, NS, NAME = "acme", "shop", "deploy-notes"
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


class _Recording:
    """A client that keeps what it was sent and answers `unfinished` to the read of the
    mutation queue."""

    def __init__(self, unfinished: int = 0) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.unfinished = unfinished

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        self.sent.append((sql, params or {}))

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.sent.append((sql, params or {}))
        return {"n": self.unfinished}


async def test_skill_delete_statement() -> None:
    """Fails on a `DELETE FROM`, on `mutations_sync` other than 0, on a value written
    into the text, and when a revision's removal and the whole skill's share a tag."""
    ch = _Recording()
    await repo.remove_below(ORG, NS, NAME, 7, revision=2, acts=REVISION_ACTS, ch=ch)
    await repo.remove_below(ORG, NS, NAME, 7, ch=ch)
    (one, one_params), (whole, whole_params) = ch.sent
    for sql in (one, whole):
        assert sql.startswith("ALTER TABLE loom.skills DELETE WHERE ")
        assert "DELETE FROM" not in sql and "lightweight" not in sql
        assert sql.endswith("SETTINGS mutations_sync = 0")
        assert "seq < {seq:UInt32}" in sql and "({tag:String} = {tag:String})" in sql
        assert not any(value in sql for value in (ORG, NS, NAME, "save", "skill_delete:"))
    assert "revision = {rev:UInt32} AND act IN {acts:Array(String)}" in one
    assert "revision" not in whole and "act IN" not in whole
    assert one_params == {
        "org": ORG,
        "ns": NS,
        "name": NAME,
        "seq": 7,
        "rev": 2,
        "acts": ["save", "publish", "reject"],
        "tag": one_params["tag"],
    }
    assert whole_params == {
        "org": ORG,
        "ns": NS,
        "name": NAME,
        "seq": 7,
        "tag": whole_params["tag"],
    }
    assert (
        one_params["tag"].startswith("skill_delete:") and one_params["tag"] != whole_params["tag"]
    )


async def test_skill_delete_statement_is_found_by_its_tag() -> None:
    """Fails when the read of the mutation queue asks for another tag than the one the
    removal's command carries, or counts a finished mutation as running."""
    ch = _Recording(unfinished=1)
    await repo.remove_below(ORG, NS, NAME, 7, revision=2, acts=REVISION_ACTS, ch=ch)
    assert await repo.removal_unfinished(ORG, NS, NAME, 7, revision=2, ch=ch) is True
    (_, removal), (read, asked) = ch.sent
    assert asked["tag"] == removal["tag"] and (asked["db"], asked["t"]) == ("loom", "skills")
    assert "FROM system.mutations" in read and "is_done = 0" in read
    assert "position(command, {tag:String}) > 0" in read
    # Another seq, revision, name, namespace or org is another removal.
    others = (
        (ORG, NS, NAME, 8, 2),
        (ORG, NS, NAME, 7, 0),
        (ORG, NS, "other", 7, 2),
        (ORG, "elsewhere", NAME, 7, 2),
        ("other-org", NS, NAME, 7, 2),
    )
    tags = {repo._removal_tag(*other) for other in others}
    assert len(tags) == 5 and removal["tag"] not in tags
    assert await repo.removal_unfinished(ORG, NS, NAME, 7, ch=_Recording()) is False


def _row(seq: int, act: str, revision: int, **fields: Any) -> dict[str, Any]:
    row = {
        "org": ORG,
        "namespace": NS,
        "name": NAME,
        "seq": seq,
        "act": act,
        "revision": revision,
        "content_sha256": "" if act == "delete" and not revision else "a" * 64,
        "content": "the text" if act == "save" else "",
        "actor": "human:ada@example.com",
        "source_class": "asserted",
        "at": "2030-01-01 00:00:00",
    }
    return {**row, **fields}


async def _seeded(path: Path) -> KeptCH:
    """One skill with two decided revisions, an `archive` row, the `delete` row of
    revision 1 at `seq` 7 and rows above it; and rows of the same shape under another
    name, namespace and org."""
    ch = KeptCH(path, ddl("skills"))
    rows = [
        _row(1, "save", 1),
        _row(2, "publish", 1),
        _row(3, "reject", 1),
        _row(4, "save", 2),
        _row(5, "archive", 1),
        _row(6, "delete", 3),
        _row(7, "delete", 1),
        # At and above the `delete` row: never removed, whatever they name.
        _row(8, "archive", 1),
        _row(9, "save", 1),
    ]
    rows += [_row(1, "save", 1, name="other-notes")]
    rows += [_row(1, "save", 1, namespace="elsewhere")]
    rows += [_row(1, "save", 1, org="other-org")]
    await ch.insert("loom.skills", rows)
    return ch


async def _left(ch: KeptCH) -> list[tuple[str, str, str, int, str, int]]:
    rows = await ch.query_all(
        "SELECT org, namespace, name, seq, act, revision FROM loom.skills "
        "ORDER BY org, namespace, name, seq"
    )
    return [
        (r["org"], r["namespace"], r["name"], int(r["seq"]), r["act"], int(r["revision"]))
        for r in rows
    ]


_OTHERS = [
    (ORG, "elsewhere", NAME, 1, "save", 1),
    (ORG, NS, "other-notes", 1, "save", 1),
    ("other-org", NS, NAME, 1, "save", 1),
]


def _ours(*rows: tuple[int, str, int]) -> list[tuple[str, str, str, int, str, int]]:
    """The rows left, in the read's order: another namespace, this skill, another name,
    another org."""
    return [_OTHERS[0], *((ORG, NS, NAME, *row) for row in rows), *_OTHERS[1:]]


@needs_clickhouse
async def test_skill_delete_statement_removes_one_revisions_rows(tmp_path: Path) -> None:
    """Fails when a revision's removal leaves one of its `save`, `publish` or `reject`
    rows below the `delete` row, or removes an `archive` or `delete` row, a row of
    another revision, a row at or above the `delete` row, or another skill's row."""
    ch = await _seeded(tmp_path)
    await repo.remove_below(ORG, NS, NAME, 7, revision=1, acts=REVISION_ACTS, ch=ch)
    assert await _left(ch) == _ours(
        (4, "save", 2),
        (5, "archive", 1),
        (6, "delete", 3),
        (7, "delete", 1),
        (8, "archive", 1),
        (9, "save", 1),
    )
    # The mutation ran to its end here, and its command holds the tag a repeat reads.
    assert await repo.removal_unfinished(ORG, NS, NAME, 7, revision=1, ch=ch) is False
    found = await ch.query_one(
        "SELECT count() AS n FROM system.mutations WHERE table = 'skills' "
        "AND position(command, {tag:String}) > 0",
        {"tag": repo._removal_tag(ORG, NS, NAME, 7, 1)},
    )
    assert int(found["n"]) == 1


@needs_clickhouse
async def test_skill_delete_statement_removes_a_whole_skills_rows(tmp_path: Path) -> None:
    """Fails when the whole skill's removal leaves a row of the name below its `delete`
    row, or removes that row, a row above it, or another skill's row."""
    ch = await _seeded(tmp_path)
    await repo.remove_below(ORG, NS, NAME, 7, ch=ch)
    assert await _left(ch) == _ours((7, "delete", 1), (8, "archive", 1), (9, "save", 1))
