"""Statements over loom.memory_instruction_refs (which memories a repository's instruction
files carry, which a review refused or kept, and each namespace's watermark), and the
locate of a repository's memories in loom.memory.

The refs table is `ReplacingMergeTree(version)`. No read filters `state` under `FINAL`: a
predicate ClickHouse moved to PREWHERE would drop the newer row before the merge and bring
the older one back, so every read selects `state` and the caller filters in Python.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from server.core import governance_journal
from server.core.ch import statement_ceilings
from server.core.ch_errors import TOO_MANY_ROWS_CODE, error_code
from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.instruction_lines import NIL_ID
from server.memory.store.code_links import erasing_orgs
from server.settings import settings

log = logging.getLogger(__name__)

TABLE = "loom.memory_instruction_refs"

# Rows `refs_for_repo` reads for one repository: far above any real repository, and a
# bound on a read every sync and every hide of the repository makes.
REFS_PER_REPO = 5_000


class LocateTooBroad(Exception):
    """The locate of a repository's memories passed its row ceiling."""


@dataclass(frozen=True, slots=True)
class RefRow:
    """One row of loom.memory_instruction_refs without its `org` and `repo_id`.
    `memory_id` is text; `loaded_by` a tuple, so the row can be compared and hashed."""

    namespace: str
    memory_id: str
    agent: str = ""
    user_id: str = "-"
    session_id: str = "-"
    memory_key: str = ""
    repo_name: str = ""
    path: str = ""
    content_sha8: str = ""
    state: str = "present"
    declined_sha8: str = ""
    loaded_by: tuple[str, ...] = ()
    commit: str = ""
    committed_at: int = 0
    version: int = 0

    @property
    def key(self) -> tuple[str, str]:
        return self.namespace, self.memory_id


@dataclass(frozen=True, slots=True)
class Located:
    """A key of loom.memory tagged for the repository, as its newest tagged version has it."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    memory_id: str
    tags: tuple[str, ...]
    status: str
    live: bool
    reinforcement_count: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class MemoryRef:
    """A memory's newest ref in one repository, for memory.get."""

    repo_id: str
    repo_name: str
    path: str
    commit: str
    state: str
    content_sha8: str
    declined_sha8: str


_LOCATE_SQL = """
SELECT namespace, agent, user_id, session_id, memory_key,
       argMax(memory_id, version)             AS head_id,
       argMax(tags, version)                  AS head_tags,
       argMax(status, version)                AS head_status,
       argMax(tombstoned_at IS NULL, version) AS head_live,
       argMax(reinforcement_count, version)   AS head_reinforcement,
       max(updated_at)                        AS last_updated
FROM loom.memory
WHERE org = {{org:String}}
  AND namespace IN {{nss:Array(String)}}
  AND has(tags, {{repo:String}}){prefixes}{scope}
GROUP BY namespace, agent, user_id, session_id, memory_key
ORDER BY last_updated DESC
LIMIT {{cap:UInt32}}
"""


async def locate_repo_keys(
    org: str,
    namespaces: Sequence[str],
    repo_tag: str,
    *,
    scope: ReadFilters,
    prefixes: Sequence[str] = (),
    cap: int = 20_000,
    ch: _CHClient | None = None,
) -> list[Located]:
    """The keys of `namespaces` whose newest tagged version carries `repo_tag`, the most
    recently updated first, at most `cap`. With `prefixes` (each the first 13 characters
    of a memory id's text, `uuid_prefix`), only keys whose memory id starts with one.
    No `FINAL`, so the `tags` bloom filter skips granules; a later version that dropped
    the tag is caught by the caller's head check. Raises `LocateTooBroad` past
    `memory_instructions_locate_max_rows_to_read` rows read."""
    params: dict[str, Any] = {"org": org, "nss": list(namespaces), "repo": repo_tag, "cap": cap}
    prefix_clause = ""
    if prefixes:
        params["prefixes"] = list(prefixes)
        prefix_clause = "\n  AND substring(toString(memory_id), 1, 13) IN {prefixes:Array(String)}"
    sql = _LOCATE_SQL.format(prefixes=prefix_clause, scope=scope_and(scope, params))
    ceiling = settings.memory_instructions_locate_max_rows_to_read
    try:
        with statement_ceilings(max_rows_to_read=ceiling):
            rows = await (ch or _default_client()).query_all(sql, params)
    except Exception as e:
        if error_code(e) == TOO_MANY_ROWS_CODE:
            raise LocateTooBroad from e
        raise
    return [
        Located(
            namespace=str(r["namespace"]),
            agent=str(r["agent"]),
            user_id=str(r["user_id"]),
            session_id=str(r["session_id"]),
            memory_key=str(r["memory_key"]),
            memory_id=str(r["head_id"]),
            tags=tuple(r["head_tags"]),
            status=str(r["head_status"]),
            live=bool(r["head_live"]),
            reinforcement_count=int(r["head_reinforcement"]),
            updated_at=r["last_updated"],
        )
        for r in rows
    ]


# In sort-key order, so a cut past the cap is the same rows every time, and each namespace
# that keeps any row keeps its watermark (the all-zero memory id sorts first).
_REFS_FOR_REPO_SQL = """
SELECT namespace, memory_id, agent, user_id, session_id, memory_key, repo_name, path,
       content_sha8, state, declined_sha8, loaded_by, commit, committed_at, version
FROM loom.memory_instruction_refs FINAL
WHERE org = {org:String} AND repo_id = {repo:String}
ORDER BY namespace, memory_id
LIMIT {cap:UInt32}
"""


async def refs_for_repo(
    org: str, repo_id: str, *, ch: _CHClient | None = None
) -> dict[tuple[str, str], RefRow]:
    """Every ref of the repository, watermark rows included, keyed by (namespace,
    memory_id). A key-prefix read under `FINAL`. Past `REFS_PER_REPO` rows only the first
    `REFS_PER_REPO` in sort-key order are returned: a sync then misses some, and the hide
    serves their memories, the safe direction."""
    rows = await (ch or _default_client()).query_all(
        _REFS_FOR_REPO_SQL, {"org": org, "repo": repo_id, "cap": REFS_PER_REPO + 1}
    )
    if len(rows) > REFS_PER_REPO:
        rows = rows[:REFS_PER_REPO]
        log.warning("instruction refs: repository %s holds more than %d", repo_id, REFS_PER_REPO)
    refs = (
        RefRow(
            namespace=str(r["namespace"]),
            memory_id=str(r["memory_id"]),
            agent=str(r["agent"]),
            user_id=str(r["user_id"]),
            session_id=str(r["session_id"]),
            memory_key=str(r["memory_key"]),
            repo_name=str(r["repo_name"]),
            path=str(r["path"]),
            content_sha8=str(r["content_sha8"]),
            state=str(r["state"]),
            declined_sha8=str(r["declined_sha8"]),
            loaded_by=tuple(r["loaded_by"]),
            commit=str(r["commit"]),
            committed_at=int(r["committed_at"]),
            version=int(r["version"]),
        )
        for r in rows
    )
    return {ref.key: ref for ref in refs}


# `argMax`, not `FINAL`: the bloom filter on `memory_id` then skips granules inside the
# org's range. `namespace` is in the predicate: a restored namespace keeps memory ids, and
# another namespace's refs must not show.
_REFS_FOR_MEMORIES_SQL = """
SELECT repo_id, memory_id,
       argMax(repo_name, version)     AS last_repo_name,
       argMax(path, version)          AS last_path,
       argMax(commit, version)        AS last_commit,
       argMax(state, version)         AS last_state,
       argMax(content_sha8, version)  AS last_sha8,
       argMax(declined_sha8, version) AS last_declined_sha8
FROM loom.memory_instruction_refs
WHERE org = {org:String} AND namespace = {ns:String} AND memory_id IN {ids:Array(UUID)}
GROUP BY repo_id, memory_id
LIMIT 10000
"""


async def refs_for_memories(
    org: str, namespace: str, memory_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[MemoryRef]]:
    """Each memory's newest ref per repository, keyed by memory id. An undone decline (a
    `declined` row with no hash) is left out: no reader shows it."""
    if not memory_ids:
        return {}
    rows = await (ch or _default_client()).query_all(
        _REFS_FOR_MEMORIES_SQL, {"org": org, "ns": namespace, "ids": list(memory_ids)}
    )
    out: dict[str, list[MemoryRef]] = {}
    for r in rows:
        state, sha8 = str(r["last_state"]), str(r["last_sha8"])
        if state == "declined" and not sha8:
            continue
        out.setdefault(str(r["memory_id"]), []).append(
            MemoryRef(
                repo_id=str(r["repo_id"]),
                repo_name=str(r["last_repo_name"]),
                path=str(r["last_path"]),
                commit=str(r["last_commit"]),
                state=state,
                content_sha8=sha8,
                declined_sha8=str(r["last_declined_sha8"]),
            )
        )
    return out


# memory.list's `instruction_state` filter: the ids of the namespace's memories whose newest
# ref in some repository is in one of `ref_states`. `argMax`, not `FINAL`, and the state is
# tested after the merge (`HAVING`), so an older row never stands in for a newer one. A
# `declined` row with no hash is an undone decline and never matches; a watermark row's
# `synced` state is never asked for. The list, its counts and the score order read it as a
# subquery (`reads.memory_id_where`), so the set stays in ClickHouse however large it is: a
# bound id list stops fitting one form field at about 3,000 ids (`server/core/ch_params.py`).
REF_STATE_IDS_SQL = """
SELECT memory_id
FROM loom.memory_instruction_refs
WHERE org = {org:String} AND namespace = {ns:String}
GROUP BY repo_id, memory_id
HAVING toString(argMax(state, version)) IN {ref_states:Array(String)}
   AND (argMax(state, version) != 'declined' OR argMax(content_sha8, version) != '')
"""


async def any_memory_in_state(
    org: str, namespace: str, ref_states: Sequence[str], *, ch: _CHClient | None = None
) -> bool:
    """Whether some memory of the namespace has its newest ref in one of `ref_states`
    (`REF_STATE_IDS_SQL`), so a list that would match none reads nothing in loom.memory."""
    rows = await (ch or _default_client()).query_all(
        f"{REF_STATE_IDS_SQL}LIMIT 1",
        {"org": org, "ns": namespace, "ref_states": list(ref_states)},
    )
    return bool(rows)


async def org_has_refs(org: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the org holds any ref: an org that never synced reads no ref anywhere."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT 1 AS one FROM {TABLE} WHERE org = {{org:String}} LIMIT 1", {"org": org}
    )
    return bool(rows)


async def insert_refs(
    org: str, repo_id: str, rows: Sequence[RefRow], *, ch: _CHClient | None = None
) -> None:
    """Write `rows` for the repository; `observed_at` takes its default. Where the org had a
    recent erasure, the refs just written of memories gone from loom.memory are deleted
    again: a sync that read before the erasure's `code_links.delete` step would otherwise
    bring back what it removed."""
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(
        TABLE,
        [
            {**asdict(r), "org": org, "repo_id": repo_id, "loaded_by": list(r.loaded_by)}
            for r in rows
        ],
    )
    with governance_journal.not_journalled("erasure.fence"):
        await _drop_refs_of_erased(ch, org, repo_id, rows)


async def _drop_refs_of_erased(
    ch: _CHClient, org: str, repo_id: str, rows: Sequence[RefRow]
) -> None:
    """Delete the refs `rows` wrote whose memory has no row left in its namespace of
    loom.memory, when the org has an erasure not finished or finished in the last day
    (`erasing_orgs`). Only versions up to the newest one written go, so a ref another sync
    wrote since, at a higher version, stays for that sync's own check. Watermark rows name
    no memory and stay."""
    written = {r.key: r.version for r in rows if r.memory_id != NIL_ID}
    if not written or not await erasing_orgs(ch, [org]):
        return
    left = await query_all_sliced(
        ch,
        "SELECT DISTINCT namespace, toString(memory_id) AS mid FROM loom.memory "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
        "AND memory_id IN {ids:Array(UUID)}",
        {
            "org": org,
            "nss": sorted({ns for ns, _ in written}),
            "ids": sorted({mid for _, mid in written}),
        },
        "ids",
    )
    gone = sorted(written.keys() - {(str(r["namespace"]), str(r["mid"])) for r in left})
    if not gone:
        return
    upto = max(written[key] for key in gone)
    for part in chunks(gone):
        await ch.execute(
            "DELETE FROM loom.memory_instruction_refs WHERE org = {org:String} "
            "AND repo_id = {repo:String} "
            "AND (namespace, memory_id) IN {keys:Array(Tuple(String, UUID))} "
            "AND version <= {upto:UInt64} SETTINGS lightweight_deletes_sync = 2",
            params={"org": org, "repo": repo_id, "keys": part, "upto": upto},
        )
