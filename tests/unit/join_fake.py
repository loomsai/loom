"""`namespace.join` against fakes: the directory row it reads, the admins it lists and
the grant rows it writes, for the tests that drive the handler without ClickHouse."""

from __future__ import annotations

from typing import Any

import pytest


class JoinCH:
    """The join's ClickHouse: `query_one` answers the directory row, `query_all` the
    namespace's admins (`admins`); the grant rows written land in `inserted`."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.inserted: list[dict[str, Any]] = []
        self.admins: list[str] = []

    async def query_one(self, *_: Any, **__: Any) -> dict[str, Any] | None:
        return self.row

    async def query_all(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"subject": a} for a in self.admins]


def directory_row(**kw: Any) -> dict[str, Any]:
    """A directory row as the join reads it: an active private code namespace whose rule
    is open, with `kw` over it."""
    base: dict[str, Any] = {
        "visibility": "private",
        "active": True,
        "requires_approval": False,
        "kind": "code",
        "join_policy": "open",
    }
    base.update(kw)
    return base


def wire_join(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None) -> JoinCH:
    """`namespace.join` as `alice`, with no other spelling tied to her, on `row` (None: no
    directory row). She holds no grant until a test replaces `grants_repo.find_any_grant`;
    `stored_spellings` answers the spellings that call returns a grant for."""
    import server.auth.aliases as aliases
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_membership as ns
    from server.identity.store import grants as grants_repo

    ch = JoinCH(row)
    monkeypatch.setattr(ns, "get_client", lambda: ch)
    monkeypatch.setattr(registry, "resolve_subject", lambda *_a, **_k: "alice")

    async def _none(*_: Any, **__: Any) -> None:
        return None

    async def _alone(org: str, subject: str, **_: Any) -> tuple[list[str], bool]:
        return [subject], False

    async def _stored(org: str, namespace: str, spellings: list[str], **_: Any) -> list[str]:
        return [
            s for s in spellings if await grants_repo.find_any_grant(org, namespace, s) is not None
        ]

    async def _insert(row_: dict[str, Any], **_: Any) -> None:
        ch.inserted.append(row_)

    monkeypatch.setattr(aliases, "verified_tie", _alone)
    monkeypatch.setattr(grants_repo, "find_any_grant", _none)
    monkeypatch.setattr(grants_repo, "stored_spellings", _stored)
    monkeypatch.setattr(grants_repo, "insert_row", _insert)
    return ch
