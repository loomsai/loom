"""The namespace registry's answer to "what class is this traffic?".

Every live namespace has a `loom.namespaces` row with a `kind`; the onboarding kit puts
`traffic_class:<value>` in the row's tags. This module reads that row once per (org,
namespace) per process, keeps the class for `traffic_class_registry_ttl_seconds`, and offers
two views of the cache:

* `cached_class(org, namespace)` — synchronous, cache only. The HTTP
  transport's rate-limit check runs BEFORE authorization (an anonymous
  request must 401 without touching a tenant's bucket), so it may not read
  the registry; it takes what the cache holds, and the request's hint
  otherwise. A call without a principal never reads it: its class is its hint, whatever
  the cache holds.
* `registry_class(org, namespace)` — the point read, after authorization,
  filling the cache. Best-effort: a registry failure yields '' (no row) and
  is retried on the next request. Never raises.

A miss (no row) is cached too, for the same TTL, so a namespace nobody
registered costs one read per TTL, not one per request.

Under the Postgres authority the row is read from the registry's Postgres head by key, with
the capture consent column, which fills the consent cache too: the request reads its consent
next. A registry notice drops the entry it names, or every entry of the org for a move that
names none (`grant_cache.on_namespace`).
"""

from __future__ import annotations

import logging
from typing import Any, Final

from server.core import pg, pg_registry
from server.core.registry_snapshots import NamedEntries
from server.core.ttl_cache import TtlCache
from server.observability import capture_consent
from server.observability.traffic_class import BENCH, class_from_registry_row
from server.settings import settings

log = logging.getLogger("loom.traffic_class")

_MISSING = ("", "-", "*")

REGISTRY_CLASS_SQL = """
SELECT kind, tags
FROM loom.namespaces FINAL
WHERE org = {org:String} AND namespace = {ns:String}
LIMIT 1
"""

_PG_CLASS_COLUMNS = ("kind", "tags", *capture_consent.COLUMNS)


def _ttl() -> float:
    return max(1.0, float(settings.traffic_class_registry_ttl_seconds))


_cache: Final[NamedEntries[str]] = NamedEntries(
    TtlCache(_ttl, name="identity.traffic_class", maxsize=200_000)
)


def cached_class(org: str | None, namespace: str | None) -> str | None:
    """The cached class ('' = a row was looked up and there is none); None
    when the cache holds nothing fresh for the pair."""
    if not org or not namespace:
        return None
    return _cache.get((org, namespace))


def forget_all() -> None:
    """Test seam: drop the process cache."""
    _cache.clear()


async def registry_class(org: str | None, namespace: str | None, *, ch: Any | None = None) -> str:
    """The class the registry row implies (see
    `traffic_class.class_from_registry_row`); '' when there is no row or the
    read failed. Cached per (org, namespace) for the TTL."""
    if not org or not namespace or org in _MISSING or namespace in _MISSING:
        return ""
    hit = cached_class(org, namespace)
    if hit is not None:
        return hit
    before = _cache.before_read(org)
    try:
        if pg.enabled():
            consent_before = capture_consent.before_read(org)
            row = await pg_registry.row(org, namespace, _PG_CLASS_COLUMNS)
            capture_consent.keep_row(org, namespace, row, consent_before)
        else:
            if ch is None:
                from server.core.ch import get_client

                ch = get_client()
            row = await ch.query_one(REGISTRY_CLASS_SQL, params={"org": org, "ns": namespace})
        cls = class_from_registry_row(row)
        _cache.put((org, namespace), cls, before)
        return cls
    except Exception as e:  # noqa: BLE001 — a class lookup never fails a request
        log.debug("traffic class registry read failed for %s/%s: %s", org, namespace, e)
        return ""


def note_registered(org: str, namespace: str, row: dict[str, Any]) -> None:
    """A registration this process just wrote. Drop the entry, which voids a read under way
    (it may have begun before the write); under ClickHouse-only then cache the row's class,
    so the next request does not re-read a row we have in hand. Under the Postgres authority
    the drop alone: another write's notice may have arrived since, and an
    autoregistration's row may have lost to an explicit one."""
    if not org or not namespace:
        return
    _cache.pop((org, namespace))
    if not pg.enabled():
        _cache.put((org, namespace), class_from_registry_row(row), _cache.before_read(org))


def namespace_prefix_hint(namespace: str | None) -> str:
    """`bench` when the namespace is under one of the registry's bench
    prefixes — the kind a token's first write registers it as — so the
    very first request into a fresh bench namespace is classed before its
    row exists. '' otherwise."""
    if not namespace:
        return ""
    try:
        from server.identity.app.namespace_autoregister import classify_kind

        return BENCH if classify_kind(namespace) == BENCH else ""
    except Exception:  # noqa: BLE001 — a hint, never a failure
        return ""


def classify_cached(
    auth: Any, org: str | None, namespace: str | None, raw_args: dict[str, Any] | None
) -> tuple[str, str]:
    """The request's class from what is known WITHOUT a read: the token claim,
    the cached registry class, the request's hint (its field / tag /
    consumer, or a bench-prefixed namespace). For the rate-limit check that
    runs before authorization. Without a principal the cache is not read: what it
    holds may be another caller's."""
    from server.observability.traffic_class import request_hint, resolve_traffic_class

    claim = str(getattr(auth, "traffic_class", "") or "") if auth is not None else ""
    return resolve_traffic_class(
        claim=claim,
        registry_class=cached_class(org, namespace) if auth is not None else None,
        hint=request_hint(raw_args) or namespace_prefix_hint(namespace),
    )


async def classify(
    auth: Any, org: str | None, namespace: str | None, raw_args: dict[str, Any] | None
) -> tuple[str, str]:
    """The request's class, reading the registry row when the claim does not
    settle it and the cache holds nothing. For after authorization. Without a
    principal no row is read: the hint decides (`classify_cached`)."""
    from server.observability.traffic_class import (
        SOURCE_CLAIM,
        request_hint,
        resolve_traffic_class,
    )

    cls, source = classify_cached(auth, org, namespace, raw_args)
    if auth is None or source == SOURCE_CLAIM or cached_class(org, namespace) is not None:
        return cls, source
    reg = await registry_class(org, namespace)
    return resolve_traffic_class(
        claim="",
        registry_class=reg,
        hint=request_hint(raw_args) or namespace_prefix_hint(namespace),
    )


__all__ = [
    "REGISTRY_CLASS_SQL",
    "cached_class",
    "classify",
    "classify_cached",
    "forget_all",
    "namespace_prefix_hint",
    "note_registered",
    "registry_class",
]
