"""The locate of memory.definitions.disputes: a namespace's live namespace-wide
definitions (`definition_heads`) and the names each one writes, with no other part of a
value (`definition_claims`)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.definitions import DEFINITION_KEY_PREFIX
from server.memory.domain.memory_types import DEFINITION


async def definition_heads(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The first `limit` active namespace-wide `definition` heads under `definition/`, by
    key: `memory_key`, `memory_id`, `version` and `redacted` (whether the head is
    redacted), located under FINAL and with no part of a value. A write to a definition
    changes this answer: it adds a head, removes one, or replaces one's version; a
    redaction that rewrites a head at its own version sets its `redacted`.

    One thread: the read is a few hundred rows of key columns, and on a busy server
    each further thread of a FINAL read waits for a core longer than it works."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "prefix": DEFINITION_KEY_PREFIX,
        "type": DEFINITION,
        "lim": limit,
    }
    return await ch.query_all(
        f"""
        SELECT memory_key, memory_id, version, redacted_at IS NOT NULL AS redacted
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND agent = '-' AND user_id = '-' AND session_id = '-'
          AND startsWith(memory_key, {{prefix:String}})
          AND memory_type = {{type:String}} AND status = 'active'
          AND tombstoned_at IS NULL{scope_and(scope, params)}
        ORDER BY memory_key
        LIMIT {{lim:UInt32}}
        SETTINGS max_threads = 1
        """,
        params=params,
    )


async def definition_claims(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    heads: Sequence[tuple[str, int]],
    names_max: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The names of the namespace-wide definitions at `heads`, the `(memory_id, version)`
    pairs `definition_heads` located, by key: `memory_key`, `memory_id`, `version`,
    `value_len`, `expires_at`, `valid_to`, `invalid_at`, `term` (the value's `term` when
    it is a string) and `aliases_raw` (the JSON text of its `aliases`, '' when it has
    none). Both read '' for a row labelled `high` and for one whose two texts pass
    `names_max` bytes together, so neither's names leave the store.

    The rows are read by `(memory_id, version)` without FINAL, so superseded versions
    and other identities cost no value read. No pair, no statement."""
    if not heads:
        return []
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "prefix": DEFINITION_KEY_PREFIX,
        "heads": [(str(memory_id), int(version)) for memory_id, version in heads],
        "names_max": names_max,
    }
    return await ch.query_all(
        f"""
        WITH
            if(JSONType(value, 'term') = 'String', JSONExtractString(value, 'term'), '')
                AS written_term,
            JSONExtractRaw(value, 'aliases') AS written_aliases,
            sensitivity = 'high'
                OR length(written_term) + length(written_aliases) > {{names_max:UInt32}}
                AS withheld
        SELECT memory_key, memory_id, version, value_len, expires_at, valid_to, invalid_at,
               if(withheld, '', written_term) AS term,
               if(withheld, '', written_aliases) AS aliases_raw
        FROM loom.memory
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND agent = '-' AND user_id = '-' AND session_id = '-'
          AND startsWith(memory_key, {{prefix:String}})
          AND (memory_id, version) IN {{heads:Array(Tuple(UUID, UInt64))}}{scope_and(scope, params)}
        ORDER BY memory_key
        LIMIT 1 BY memory_id, version
        """,
        params=params,
    )
