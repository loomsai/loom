"""The one-item readers a fresh read re-reads a cited copy with, one per source kind.

A kind registers its reader with `register(kind, reader, binds=..., stored=...)` when its
module is imported; `reader_for` imports every module of `_READER_MODULES` once, so a
process that never imported one still finds its readers. A reader takes the source, the
copy's address and `ReadOptions`, and answers the item's current state (`ItemRead`) or
why it read none (`ReadUnavailable`). It runs under the credential `read_once` checked out
of the source, a shared source's own or the owner's connected account, and never writes
the copy.

The live plane calls these through `server.live.app.fresh`, which runs each read as one
leg of the live broker and imports the knowledge app inside its functions. It reads no
knowledge store itself, so the source a fresh read re-reads with is read here (`source`),
and so is whether one of the source's exclusion rules keeps the copy out (`excluded`).
"""

from __future__ import annotations

import functools
import importlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Literal

from server.clients._checked_access import CheckedAccess, Credential
from server.core.ch import sequential_reads
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.fresh import FreshState
from server.knowledge.app import connected_accounts, mirrors, source_rules, sources
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as source_store


@dataclass(frozen=True, slots=True)
class ItemRead:
    """One item as its upstream reads now. A state other than `present` holds no more
    than its `status`."""

    state: FreshState
    revision: str | None = None
    source_modified_at: datetime | None = None
    status: str | None = None
    title: str | None = None
    # Read only when asked (`ReadOptions.text`).
    text: str | None = field(default=None, repr=False)
    permalink: str | None = None
    # The item's current access list, read only for a source whose copies sit in a mirror.
    access: AccessList | None = None
    # The item changed in a way its revision does not show, which its sync fetches again
    # for: a slack thread whose parent was edited or deleted, or that lost a reply, keeps
    # its newest reply's time.
    changed: bool = False


@dataclass(frozen=True, slots=True)
class ReadUnavailable:
    """Why a reader read no state: the upstream's or the budget's rate limit, the leg's
    deadline, an upstream failure, or a credential that does not open or was refused."""

    reason: Literal["rate_limited", "deadline", "unavailable", "credential"]
    retry_after_s: float | None = None


@dataclass(frozen=True, slots=True)
class ReadOptions:
    # Read the item's text too.
    text: bool
    # time.monotonic(): the reader's calls stop here.
    deadline: float
    upstream_id: str = ""
    # The copy's revision: a reader may skip the text when the live revision equals it.
    stored_revision: str = ""
    # What the reader's `stored` took from the copy's metadata (`FreshItem.stored`).
    stored: Mapping[str, str] = field(default=MappingProxyType({}), hash=False)
    # What `read_once` checked out; None outside it.
    credential: Credential | None = field(default=None, repr=False)


ReadItem = Callable[[KnowledgeSource, str, ReadOptions], Awaitable[ItemRead | ReadUnavailable]]
Stored = Callable[[Mapping[str, Any]], dict[str, str]]


def _every_address(address: str) -> bool:
    return True


def _nothing_stored(metadata: Mapping[str, Any]) -> dict[str, str]:
    return {}


@dataclass(frozen=True, slots=True)
class ReaderEntry:
    reader: ReadItem
    # Whether the kind can re-read the copy at an address.
    binds: Callable[[str], bool]
    # Takes from a copy's metadata the fields the reader compares to tell that the item
    # changed when its revision does not show it.
    stored: Stored = _nothing_stored


READERS: dict[str, ReaderEntry] = {}
_READER_MODULES: tuple[str, ...] = ("server.knowledge.app.read_item_native",)


def register(
    kind: str,
    reader: ReadItem,
    *,
    binds: Callable[[str], bool] | None = None,
    stored: Stored | None = None,
) -> None:
    """Register `kind`'s reader; `binds` (every address by default) says which copies it
    can re-read, and `stored` (nothing by default) what of a copy's metadata it reads in
    `ReadOptions.stored`. A second registration of one kind raises RuntimeError."""
    if kind in READERS:
        raise RuntimeError(f"a reader for {kind} is registered already")
    READERS[kind] = ReaderEntry(reader, binds or _every_address, stored or _nothing_stored)


@functools.cache
def _load() -> None:
    for module in _READER_MODULES:
        importlib.import_module(module)


def reader_for(kind: str) -> ReaderEntry | None:
    """The reader of `kind`, or None when no module registers one."""
    _load()
    return READERS.get(kind)


async def source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
    """The active source of that name, as a fresh read re-reads its item."""
    with sequential_reads():
        return await source_store.get_source(org, namespace, name)


async def excluded(src: KnowledgeSource, address: str) -> bool:
    """Whether one of `src`'s active exclusion rules removes its copy at `address` whole,
    each judged on the copy as stored (`source_rules.copies_matched`). Every active rule
    applies from its save, a rule whose change is still pending included, as the sync
    gate applies them: a fresh read is an upstream read, while governance removes the
    copy only once the rule's change applies. One rules read; with a rule, the namespace's
    mirror for a mirrored source (its registry row names none), one read of the copy and,
    for a kind that judges by one, its turn map. RulesUnreadable when a rule does not
    decode or the rules read fails; any other failed read raises."""
    rules = await source_rules.rules_of(src)
    if not rules.rules:
        return False
    homed = await mirrors.homed(src)
    return address in await source_rules.copies_matched(homed, rules.rules, [address])


async def read_once(
    src: KnowledgeSource, entry: ReaderEntry, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """The item at `address` read under `src`'s credential: a shared source's own, or for
    a connected source the caller's own account, checked again around the read. A
    credential that does not open, or an account or caller whose standing no longer
    holds, answers `credential`; the checkout's own deadline answers `deadline`."""
    if src.credential_mode == "shared":
        credential = sources.credential_of(src, warn=False)
        if not credential:
            return ReadUnavailable("credential")
        return await entry.reader(src, address, replace(opts, credential=credential))
    if src.credential_mode != "connected":
        return ReadUnavailable("credential")
    try:
        authority = await connected_accounts.resolve(
            src.org,
            src.namespace,
            src.name,
            deadline=opts.deadline,
            expected_source_id=src.source_id,
        )

        async def read(access: CheckedAccess) -> ItemRead | ReadUnavailable:
            return await entry.reader(authority.source, address, replace(opts, credential=access))

        return await authority.run(read)
    except (ValidationError, AuthInsufficientError):
        return ReadUnavailable("credential")
    except TimeoutError:
        return ReadUnavailable("deadline")
