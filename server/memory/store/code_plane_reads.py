"""The memory rows the code plane reads: the memories linked to a symbol card, the files
a user's memories name, the decisions that touch a drafted document's files and the
undecided decisions read back from merged PRs. The code plane reaches them through
`server.memory.app.code_plane_reads`, never with its own SQL over memory tables."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.decision_schema import DECISION_TAG, PR_SOURCE_TAG, SCHEMA_NAME
from server.memory.domain.fact_scope import SCOPED_SQL
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.memory_stage import UNDECIDED_SQL
from server.memory.domain.pr_block_select import SHOWABLE_SQL
from server.memory.domain.record_kinds import NOT_CURRENT_SQL
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.store.code_links import LinkedMemory
from server.memory.store.sql import FILE_LISTING_VISIBLE, PROCEDURE_GUIDANCE_FIELDS


async def served_excerpts(
    org: str,
    namespaces: Sequence[str],
    memories: Sequence[LinkedMemory],
    *,
    limit: int,
    changed: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The best `limit` served rows of `namespaces` among `memories` (live, unexpired,
    not `high`, not undecided, refuted or set aside, and not kept for one session, branch
    or person: a lesson shown on a symbol is standing guidance, the same for every
    session), each read by its identity, the table's sort key, and kept only while
    that identity still holds its memory_id; with the complete value as text (a JSON
    string value decoded) and when it was first written, for a code read's lessons. Best
    is a memory not in `changed` (its code still matches), then pinned, then the most
    confident: a file with many linked memories reads no more excerpts than the answer
    serves. Each slice of `memories` keeps its own `limit`, so the caller ranks and cuts
    again."""
    if not memories or not namespaces:
        return []
    return await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT toString(memory_id) AS mid, memory_id, memory_key, namespace,
               agent, user_id, session_id, memory_type, version, tags, files,
               if(startsWith(value, '"'), JSONExtractString(value), value) AS excerpt,
               pinned, confidence, conflict_with, CAST(status AS String) AS status_text,
               source_trace, source_class, source_resource_id, requires_review,
               verified_by, verified_sha256, verified_at, content_sha256, created_at,
               {PROCEDURE_GUIDANCE_FIELDS}
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
          AND (namespace, agent, user_id, session_id, memory_key, memory_id)
              IN {{memories:Array(Tuple(String, String, String, String, String, UUID))}}
          AND ({FILE_LISTING_VISIBLE}) AND status IN ('active', 'conflicted')
          AND NOT {UNDECIDED_SQL}
          AND NOT {NOT_CURRENT_SQL}
          AND NOT {SCOPED_SQL}
        ORDER BY memory_id IN {{changed:Array(UUID)}}, pinned DESC, confidence DESC
        LIMIT {{limit:UInt32}}
        """,
        {
            "org": org,
            "nss": sorted(set(namespaces)),
            "memories": sorted(set(memories)),
            "changed": sorted(set(changed)),
            "limit": limit,
        },
        "memories",
    )


async def user_file_paths(
    org: str,
    user_id: str,
    namespaces: Sequence[str] | None,
    *,
    scope: ReadFilters,
    limit: int = 200,
    ch: _CHClient | None = None,
) -> list[str]:
    """The distinct files the user's live memories in `namespaces` and inside `scope`
    name, sorted, at most `limit`. `namespaces=None` reads every namespace of the org
    (no caller to bound it)."""
    if namespaces is not None and not namespaces:
        return []
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "uid": user_id, "lim": int(limit)}
    in_namespaces = ""
    if namespaces is not None:
        in_namespaces = "AND namespace IN {nss:Array(String)}"
        params["nss"] = list(namespaces)
    in_scope = scope_and(scope, params)
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT arrayJoin(files) AS f FROM loom.memory FINAL
        WHERE org = {{org:String}} {in_namespaces}
          AND user_id = {{uid:String}} AND notEmpty(files)
          AND tombstoned_at IS NULL{in_scope}
        ORDER BY f LIMIT {{lim:UInt32}}
        """,
        params,
    )
    return [str(r["f"]) for r in rows]


# A decision row (`decision_schema.is_decision`).
_DECISION_ROW = f"(memory_type = '{SCHEMA_NAME}' OR has(tags, '{DECISION_TAG}'))"
# The live decision rows of a trunk that a public description may show
# (`pr_block_select.SHOWABLE_SQL`), neither refuted nor set aside
# (`record_kinds.NOT_CURRENT_SQL`), and that name a file of a draft's scope: in `files`, the
# scope's path, a path under it or an absolute path ending in either; or by a code link
# of the trunk. A bare file name names none of a module's files for sure, so it is not
# read. Every filter sits after FINAL, so it judges each key's merged row.
_IN_SCOPE = f"""
FROM loom.memory FINAL
WHERE org = {{org:String}} AND namespace = {{ns:String}}
  AND ({FILE_LISTING_VISIBLE})
  AND status IN ('active', 'conflicted')
  AND {_DECISION_ROW}
  AND {SHOWABLE_SQL}
  AND NOT {NOT_CURRENT_SQL}
  AND (arrayExists(f -> f = {{path:String}} OR startsWith(f, {{prefix:String}})
                        OR (startsWith(f, '/') AND if({{exact:String}} = '',
                            position(f, concat('/', {{prefix:String}})) > 0,
                            endsWith(f, concat('/', {{exact:String}})))),
                   files)
       OR memory_id IN (
           SELECT memory_id FROM loom.memory_code_links FINAL
           WHERE org = {{org:String}} AND code_namespace = {{ns:String}}
             AND (path = {{path:String}} OR startsWith(path, {{prefix:String}}))
             AND namespace = {{ns:String}} AND tombstoned_at IS NULL))
"""
_SCOPE_DECIDED_SQL = f"""
SELECT memory_key, memory_id, namespace, agent, user_id, session_id, version,
       content_sha256, memory_type, tags, pinned, verified_by, verified_sha256,
       sensitivity, files
{_IN_SCOPE}
  AND NOT {UNDECIDED_SQL}
ORDER BY updated_at DESC
LIMIT {{lim:UInt32}}
"""
_SCOPE_UNDECIDED_SQL = f"""
SELECT uniqExact(memory_key) AS n
{_IN_SCOPE}
  AND {UNDECIDED_SQL}
"""


def _scope_params(org: str, trunk: str, path: str, exact: str, prefix: str) -> dict[str, Any]:
    return {"org": org, "ns": trunk, "path": path, "exact": exact, "prefix": prefix}


async def scope_decided(
    org: str,
    trunk: str,
    *,
    path: str,
    exact: str,
    prefix: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The decided decision rows of the trunk `_IN_SCOPE` reads for a draft's scope
    (`draft_doc.Scope`'s `path`, `exact` and `prefix`), newest first, at most `limit`."""
    params = {**_scope_params(org, trunk, path, exact, prefix), "lim": int(limit)}
    return await (ch or _default_client()).query_all(_SCOPE_DECIDED_SQL, params)


async def scope_undecided_count(
    org: str,
    trunk: str,
    *,
    path: str,
    exact: str,
    prefix: str,
    ch: _CHClient | None = None,
) -> int:
    """How many keys hold an undecided decision row `_IN_SCOPE` reads; no limit, and one
    key written under two identities counts once."""
    rows = await (ch or _default_client()).query_all(
        _SCOPE_UNDECIDED_SQL, _scope_params(org, trunk, path, exact, prefix)
    )
    return int(rows[0]["n"]) if rows else 0


async def undecided_pr_decisions(
    pairs: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], int]:
    """Per (org, namespace) with any, the live undecided decisions the extractor wrote for
    merged PRs: its team rows (`EXTRACTOR_AGENT`, user and session `-`, the whole sort-key
    prefix) tagged `PR_SOURCE_TAG`, in the statuses `memory.list` serves, so that list of
    the tag's undecided rows shows every row counted. Reads no row text."""
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT org, namespace, count() AS n FROM loom.memory FINAL
        PREWHERE (org, namespace) IN {{pairs:Array(Tuple(String, String))}}
          AND agent = {{agent:String}} AND user_id = '-' AND session_id = '-'
        WHERE memory_type = 'decision' AND has(tags, {{tag:String}}) AND {UNDECIDED_SQL}
          AND tombstoned_at IS NULL AND {served_status_sql()}
        GROUP BY org, namespace
        """,
        {"pairs": sorted(set(pairs)), "agent": EXTRACTOR_AGENT, "tag": PR_SOURCE_TAG},
        "pairs",
    )
    return {(str(r["org"]), str(r["namespace"])): int(r["n"]) for r in rows}
