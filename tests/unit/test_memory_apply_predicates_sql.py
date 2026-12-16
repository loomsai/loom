"""The narrowing predicates of a `memory.apply` filter, run as the statement on
clickhouse-local: `pinned`, `verified` and `has_files` select in ClickHouse the rows
`_matches` keeps in Python, so a newer head of the memory authority is judged as the
read judged its copy."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.api.models_apply import MemoryApplyInput
from server.memory.app import apply
from server.memory.store.rows import MemoryRow, _hydrate
from server.memory.store.sql import _MEMORY_FINAL_PROJECTION
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, AGENT = "acme", "notes", "writer"
H1, H2 = "a" * 64, "b" * 64
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version, "
    "tags, pinned, files, content_sha256, verified_by, verified_sha256, created_at"
)


def _row(key: str, **over: Any) -> str:
    """One `VALUES` tuple: a row tagged `old` with the content hash H1 and no pin,
    attestation or file rule. `content_sha256=None` leaves the column at its default."""
    f: dict[str, Any] = {
        "pinned": 0,
        "files": [],
        "content_sha256": H1,
        "verified_by": "",
        "verified_sha256": "",
        **over,
    }
    stored = "DEFAULT" if f["content_sha256"] is None else f"'{f['content_sha256']}'"
    return (
        f"('{ORG}', '{NS}', '{AGENT}', '-', '-', '{key}', 'semantic', '\"text of {key}\"', 1, "
        f"['old'], {f['pinned']}, {f['files']!r}, {stored}, '{f['verified_by']}', "
        f"'{f['verified_sha256']}', '2029-06-01 00:00:00')"
    )


_ROWS = (
    _row("plain"),
    _row("pinned", pinned=1),
    # Attested for the current content, by a person and by a service account.
    _row("verified", verified_by="human:bob", verified_sha256=H1),
    _row("verified-by-ci", verified_by="process:ci", verified_sha256=H1),
    # The three attestations that do not bind the current content: of an earlier
    # content, an actor with no attested hash, and a row whose stored hash is unset.
    _row("verified-earlier", verified_by="human:bob", verified_sha256=H2),
    _row("actor-without-hash", verified_by="human:bob"),
    _row("unset-hash", verified_by="human:bob", verified_sha256=H1, content_sha256=None),
    _row("unset-both", verified_by="human:bob", verified_sha256="0", content_sha256=None),
    _row("files", files=["src/*.py", "docs/"]),
    _row("every-mark", pinned=1, files=["a.py"], verified_by="human:bob", verified_sha256=H1),
)
_SETUP = (
    ddl("memory"),
    f"INSERT INTO loom.memory ({_COLUMNS}) VALUES " + ", ".join(_ROWS),
)


def _stored() -> list[MemoryRow]:
    """Every fixture row as the filter statement's projection reads it."""
    rows = run(
        list(_SETUP),
        _MEMORY_FINAL_PROJECTION + " WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": ORG, "ns": NS},
    )
    assert len(rows) == len(_ROWS)
    return [_hydrate(r) for r in rows]


async def _selected(monkeypatch: pytest.MonkeyPatch, predicates: dict[str, bool]) -> set[str]:
    """The keys the filter statement selects, after checking that `_matches` picks the
    same rows from the whole table."""
    monkeypatch.setattr("server.core.ch.get_client", lambda: LocalCH(*_SETUP))
    inp = MemoryApplyInput(
        org=ORG,
        namespace=NS,
        agent=AGENT,
        target={"filter": {"tags_all": ["old"], **predicates}},
        action="delete",
        reason="cleanup",
        limit=100,
    )
    rows, truncated = await apply.resolve(inp)
    assert not truncated
    by_sql = {r.memory_key for r in rows}
    assert inp.target.filter is not None
    by_python = {r.memory_key for r in _stored() if apply._matches(inp.target.filter, r)}
    assert by_sql == by_python, predicates
    return by_sql


_ALL = {
    "plain",
    "pinned",
    "verified",
    "verified-by-ci",
    "verified-earlier",
    "actor-without-hash",
    "unset-hash",
    "unset-both",
    "files",
    "every-mark",
}
_MARKED = {
    "pinned": {"pinned", "every-mark"},
    "verified": {"verified", "verified-by-ci", "every-mark"},
    "has_files": {"files", "every-mark"},
}


async def test_the_statement_and_the_python_form_select_the_same_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each predicate of `true` selects the rows that carry the mark and of `false` the
    rest, in both forms; a clause that read another column, or a `_matches` that tested
    the mark another way, selects a different set here."""
    assert await _selected(monkeypatch, {}) == _ALL
    for name, marked in _MARKED.items():
        assert await _selected(monkeypatch, {name: True}) == marked, name
        assert await _selected(monkeypatch, {name: False}) == _ALL - marked, name


async def test_the_predicates_and_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bulk removal that leaves pinned and verified rows out keeps the rest, the rows
    whose attestation binds nothing included."""
    assert await _selected(monkeypatch, {"pinned": False, "verified": False}) == {
        "plain",
        "verified-earlier",
        "actor-without-hash",
        "unset-hash",
        "unset-both",
        "files",
    }
    assert await _selected(monkeypatch, {"pinned": True, "verified": True, "has_files": True}) == {
        "every-mark"
    }
    assert await _selected(monkeypatch, {"pinned": True, "has_files": False}) == {"pinned"}
