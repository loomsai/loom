"""Per-namespace consent for capturing prompt/completion text.

`langfuse_capture_io_level` is one server-wide default, which cannot express
per-person consent: it says nothing about whether *Alice* agreed. In loom a
namespace is the per-human unit (`personal-alice`), so the answer belongs there.

Resolution order, most specific first:

    namespace.capture_generation_io = false  -> "off"   (no leg, ever)
    namespace.capture_generation_io = true   -> "all"   (every leg, incl. content)
    namespace.capture_generation_io = NULL   -> settings.langfuse_capture_io_level

Two design constraints drive the shape of this module:

* **The LLM path must stay query-free.** `record_content` runs inside every
  provider call. Doing what `get_namespace_rerank_config` does — a ClickHouse
  query per use — would add a round trip per generation. So the flag is resolved
  once per request and carried on the identity ContextVar; this module only
  answers from a TTL cache.
* **Fail CLOSED.** Every other observability helper in this package fails open,
  because losing telemetry is better than failing a request. This one is the
  exception: if we cannot determine consent, we do not capture. A privacy control
  that fails open is not a privacy control.

Under the Postgres authority the flag is read from the registry's Postgres head by key, a
search reads all its misses of an org in one statement, the traffic class read fills this
cache from its own read of the row (`keep_row`), and a registry notice drops the entry it
names, or every entry of the org for a move that names none (`grant_cache.on_namespace`).
"""

from __future__ import annotations

import logging
from typing import Any

from server.core import pg, pg_registry
from server.core.registry_snapshots import NamedEntries, ReadStamp
from server.core.ttl_cache import MISS, TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

# One entry per namespace, refreshed on read. 60s means a user toggling the switch
# in the UI sees it take effect within a minute — stated in the UI copy so the lag
# is not a surprise. Shorter would put a query on the hot path for no real gain;
# longer starts to feel like the setting is ignored.
_TTL_S = 60.0

# (org, namespace) -> consent or None, kept _TTL_S from its read's start
_cache: NamedEntries[bool | None] = NamedEntries(
    TtlCache(_TTL_S, name="observability.capture_consent", maxsize=5000)
)


# Capture levels, least to most permissive: a read spanning several namespaces
# captures at the first of these any one of them resolves to.
LEVELS = ("off", "query", "all")

# The registry columns consent is read from. A reader that keeps consent from its own read
# of the row (`keep_row`) selects them: a row read without them would inherit the operator's
# level.
COLUMNS = ("capture_generation_io",)


def global_default() -> str:
    """The operator's level for namespaces that have not decided."""
    level = str(settings.langfuse_capture_io_level)
    # Fail closed on an unrecognised or empty value rather than assuming the permissive end.
    return level if level in LEVELS else "off"


def _level_for(override: bool | None) -> str:
    """A namespace's stored answer as a capture level."""
    if override is None:
        return global_default()
    return "all" if override else "off"


async def resolve(org: str, namespace: str) -> str:
    """The capture level for this namespace: `"off"`, `"query"` or `"all"`.

    Async and TTL-cached: call once per request from the transport, then carry the
    answer on the identity ContextVar. Do NOT call this per LLM call.
    """
    if not org or not namespace:
        return global_default()

    key = (org, namespace)
    hit = _cache.get(key, MISS)
    if hit is not MISS:
        return _level_for(hit)

    before = before_read(org)
    override = await _load(org, namespace)
    _cache.put(key, override, before)
    return _level_for(override)


def before_read(org: str) -> ReadStamp:
    """The stamp to take just before reading `org`'s registry rows and to hand to `keep_row`
    with the row read."""
    return _cache.before_read(org)


def keep_row(org: str, namespace: str, row: dict[str, Any] | None, before: ReadStamp) -> None:
    """Keep the consent of a head row another reader read with `COLUMNS` (`registry_class`),
    unless a notice of its org arrived, or an entry was dropped here, since `before`; it
    lives the TTL from that read's start."""
    _cache.put((org, namespace), _override(row), before)


async def resolve_or_off(org: str, namespace: str) -> str:
    """`resolve`, failing closed to "off" when consent cannot be read."""
    try:
        return await resolve(org, namespace)
    except Exception:  # noqa: BLE001 — fail closed, not open
        return "off"


async def resolve_most_restrictive(org: str, namespaces: list[str]) -> str:
    """The capture level for a read that spans `namespaces`.

    One call's prompts can carry text from every namespace it searched, so the
    namespace that consented least decides: any "off" makes the whole call "off".
    An empty list resolves like an unnamed namespace (the operator default).
    """
    import asyncio

    unique = [ns for ns in dict.fromkeys(namespaces) if ns]
    if not org or not unique:
        return global_default()
    if not pg.enabled():
        levels = await asyncio.gather(*(resolve(org, ns) for ns in unique))
        return min(levels, key=LEVELS.index)
    found: dict[str, bool | None] = {}
    missing = []
    for ns in unique:
        hit = _cache.get((org, ns), MISS)
        if hit is MISS:
            missing.append(ns)
        else:
            found[ns] = hit
    if missing:
        found.update(await _load_many(org, missing))
    return min((_level_for(v) for v in found.values()), key=LEVELS.index)


async def narrow_to(org: str, namespaces: list[str]) -> None:
    """Lower this request's capture level to the most restrictive of
    `namespaces`' — a fan-out read carries text from every namespace it
    searched. Fails closed: consent that cannot be resolved captures nothing."""
    from server.observability import genai

    try:
        level = await resolve_most_restrictive(org, namespaces)
    except Exception:  # noqa: BLE001 — fail closed, not open
        level = "off"
    genai.narrow_capture_level(level)


async def level_uncached(org: str, namespace: str) -> str:
    """`resolve`'s level read past the cache, raising when the consent cannot be read, so
    a caller that deletes on `off` can tell an unreadable consent from a refusal."""
    return _level_for(await _read(org, namespace))


async def _read(org: str, namespace: str) -> bool | None:
    if pg.enabled():
        return _override(await pg_registry.row(org, namespace, COLUMNS))
    from server.core.ch import get_client, sequential_reads

    # Sequential: the read after a register may reach a replica its insert has not.
    with sequential_reads():
        row = await get_client().query_one(
            """
            SELECT capture_generation_io
            FROM loom.namespaces FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
            LIMIT 1
            """,
            params={"org": org, "ns": namespace},
        )
    return _override(row)


def _override(row: dict[str, Any] | None) -> bool | None:
    """A registry row's stored answer, None to inherit."""
    if not row:
        # An unregistered namespace has expressed no preference; inherit.
        return None
    value = row.get("capture_generation_io")
    return None if value is None else bool(value)


async def _load_many(org: str, namespaces: list[str]) -> dict[str, bool | None]:
    """Under Postgres, the stored answers of `namespaces` in one read of the head, each kept
    as `resolve` keeps its own; all False when the read fails, as `_load` fails."""
    before = before_read(org)
    try:
        rows = await pg_registry.select(
            ("namespace", *COLUMNS),
            "org = $1 AND namespace = ANY($2::text[])",
            org,
            namespaces,
        )
    except Exception as e:  # noqa: BLE001 — fail CLOSED: an unreadable consent reads as off
        log.warning("capture-consent lookup failed for %s (%s); NOT capturing", org, e)
        found: dict[str, bool | None] = dict.fromkeys(namespaces, False)
    else:
        stored = {str(r["namespace"]): _override(r) for r in rows}
        found = {ns: stored.get(ns) for ns in namespaces}
    for ns, override in found.items():
        _cache.put((org, ns), override, before)
    return found


async def _load(org: str, namespace: str) -> bool | None:
    """The namespace's stored override, or None to inherit.

    A lookup failure returns False — not None — so an unreachable store means "do not
    capture" rather than "fall back to the permissive global". The consent reads (this and
    `_load_many`) are the one place in this package that fails closed, and the reason is
    that the cost of the two failure directions is not symmetric: failing closed loses some
    debugging detail, failing open publishes text a user may have declined.
    """
    try:
        return await _read(org, namespace)
    except Exception as e:  # noqa: BLE001 — fail CLOSED: an unreadable consent reads as off
        log.warning(
            "capture-consent lookup failed for %s/%s (%s); NOT capturing",
            org,
            namespace,
            e,
        )
        # False, not None: an unreachable store must resolve to "off", never fall back to
        # the operator's (possibly permissive) level.
        return False


def invalidate(org: str = "", namespace: str = "") -> None:
    """Drop cached consent so the next request re-reads it.

    Called when a namespace's settings are written, so an operator or user who
    toggles the switch does not have to wait out the TTL.
    """
    if org and namespace:
        _cache.pop((org, namespace))
    else:
        _cache.clear()


def status() -> dict[str, Any]:
    return {"cached_namespaces": len(_cache), "global_default": global_default()}


__all__ = [
    "COLUMNS",
    "LEVELS",
    "before_read",
    "global_default",
    "invalidate",
    "keep_row",
    "resolve",
    "resolve_most_restrictive",
    "resolve_or_off",
    "status",
]
