"""A person's connected account, checked out for each call, for unit tests of the fresh
readers and the live search:

    connect(monkeypatch, src)
    await read_item.read_once(src, entry, address, opts)

`connected_accounts.resolve` then answers `Account(src)`, whose `run` hands the call
`checked(src.kind)`: an access to the source kind's upstream that validates until its
deadline a minute on."""

from __future__ import annotations

import time
from typing import Any, cast

import pytest

from server.clients._checked_access import CheckedAccess
from server.clients.connected_oauth import Kind
from server.knowledge.app import connected_accounts
from server.knowledge.domain.sources import KnowledgeSource


def checked(kind: Kind = "gdrive", token: str = "token-acme") -> CheckedAccess:
    """A checked-out account's access to `kind`'s upstream, which the reader hands to the
    client as it is."""

    async def valid() -> None:
        return None

    return CheckedAccess(token, kind=kind, deadline=time.monotonic() + 60, validate=valid)


class Account:
    """`src`'s connected account, in place of a `connected_accounts.SourceAuthority`."""

    def __init__(self, src: KnowledgeSource) -> None:
        self.source = src

    async def run(self, call: Any) -> Any:
        return await call(checked(cast(Kind, self.source.kind)))


def connect(monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource) -> None:
    """`connected_accounts.resolve` answers `src`'s account, whatever it is asked."""

    async def resolve(org: str, namespace: str, name: str, **kw: Any) -> Account:
        return Account(src)

    monkeypatch.setattr(connected_accounts, "resolve", resolve)
