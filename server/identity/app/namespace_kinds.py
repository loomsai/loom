"""The kind of every namespace in an org, one statement per org, cached.

A search that fans out over "all my namespaces" spans the
memory-kind namespaces. Code and QA indexes (and bench corpora) are
namespaces too — `loom.namespaces.kind` says which — but they are addressed
by name or by their own tools (`code.*`), never swept for a personal fact.
Sweeping them would turn one `loom_search` over a few dozen namespaces into
hundreds of ClickHouse statements and seconds of reads.

Fail-open: an org whose directory cannot be read has no kinds but its configured
repositories', and a namespace without a kind row counts as memory — the sweep can
only narrow when the directory or the repository config says so. A check that must
not pass on a guess (a token's mint-time save target) asks `fail_closed`: a 503. The
cache mirrors `namespace_classification.restricted_set`: `_TTL_S` seconds per org.

The same read says which namespaces `namespace.delete` soft-deleted. A call that
addresses one still reaches it (its admin reviews it before bringing it back), but no
fan-out sweeps it and no call that names no namespace lands in it, so a deleted
namespace's memories stop reaching an agent's recall. Unreadable, nothing is deleted.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from typing import NamedTuple

from server.core.errors import BackendUnavailableError
from server.core.logging_config import log_value

log = logging.getLogger(__name__)


class Directory(NamedTuple):
    """An org's namespace kinds, and the namespaces soft-deleted there."""

    kinds: dict[str, str]
    deleted: frozenset[str] = frozenset()


_TTL_S = 30.0
_cache: dict[str, tuple[float, Directory]] = {}


def reset_cache() -> None:
    """Tests only."""
    _cache.clear()


def forget(org: str, namespace: str = "") -> None:
    """Expire `org`'s snapshot in this process, after a write that soft-deleted `namespace`:
    the next read sees the row on any replica (`own_write_reads`), and a read already under
    way caches nothing (`_read`). A failed read still serves the expired snapshot, which
    counts `namespace` deleted. Other processes see it within `_TTL_S`, as every process
    sees a row brought back, which only hides it longer."""
    hit = _cache.get(org)
    kept = hit[1] if hit else Directory(configured_kinds(org))
    _cache[org] = (0.0, kept._replace(deleted=kept.deleted | {namespace}) if namespace else kept)


def configured_kinds(org: str) -> dict[str, str]:
    """`code` for each repository the code config lists in `org` (`config_entries`):
    one with no directory row is a repository all the same."""
    from server.code.domain.index.repos import config_entries

    return {r.namespace: "code" for r in config_entries() if r.org == org}


def _unreadable() -> BackendUnavailableError:
    return BackendUnavailableError(
        "namespace kinds could not be read; retry shortly", operation="kind_map"
    )


async def kind_map(org: str, *, fail_closed: bool = False) -> dict[str, str]:
    """`{namespace: kind}` for `org`, from the directory over `configured_kinds`; the
    configured kinds alone when the directory is unreadable, or, with `fail_closed`
    (a check that must not pass on a guess), BackendUnavailableError."""
    return (await _read(org, fail_closed=fail_closed)).kinds


async def deleted(org: str) -> frozenset[str]:
    """The namespaces soft-deleted in `org`, from `kind_map`'s cached read; none when the
    directory is unreadable."""
    return (await _read(org)).deleted


async def _read(org: str, *, fail_closed: bool = False) -> Directory:
    now = time.monotonic()
    hit = _cache.get(org)
    if hit is not None and hit[0] > now:
        return hit[1]
    from server.core.ch import get_client, own_write_reads

    client = get_client()
    if getattr(client, "_client", "absent") is None:
        # No connection yet: as unreadable as a failed read.
        if fail_closed:
            raise _unreadable()
        return Directory(configured_kinds(org))
    try:
        with own_write_reads():  # a read after `forget` sees the delete on every replica
            rows = await client.query_all(
                """
                SELECT namespace, kind, active
                FROM loom.namespaces FINAL
                WHERE org = {org:String}
                """,
                params={"org": org},
            )
    except Exception as e:  # fail open (no kinds, no narrowing) unless the caller fails closed
        if fail_closed:
            raise _unreadable() from e
        if hit is not None:
            log.warning(
                "namespace kind lookup failed for org %s; serving the last snapshot: %s",
                log_value(org),
                log_value(e),
            )
            return hit[1]
        log.warning(
            "namespace kind lookup failed for org %s; no narrowing: %s",
            log_value(org),
            log_value(e),
        )
        return Directory(configured_kinds(org))
    kinds = configured_kinds(org)
    kinds.update((str(r.get("namespace") or ""), str(r.get("kind") or "")) for r in rows or [])
    kinds.pop("", None)
    gone = frozenset(str(r["namespace"]) for r in rows or [] if not r.get("active", True))
    out = Directory(kinds, gone)
    if _cache.get(org) is hit:  # else a write forgot the snapshot while this read ran
        _cache[org] = (now + _TTL_S, out)
    return out


def keep_kinds(namespaces: Iterable[str], kinds: dict[str, str], keep: frozenset[str]) -> list[str]:
    """`namespaces` in order, minus those whose kind is known and not in
    `keep`. An unknown or empty kind stays (fail-open)."""
    return [ns for ns in namespaces if (kinds.get(ns) or "") in keep or not (kinds.get(ns) or "")]


def fanout_kinds(raw: str | None = None) -> frozenset[str]:
    """The kinds a fan-out spans (`raw`, else `memory_search_fanout_kinds`;
    a comma list, empty = every kind)."""
    from server.settings import settings

    raw = str(settings.memory_search_fanout_kinds) if raw is None else raw
    return frozenset(k.strip() for k in raw.split(",") if k.strip())
