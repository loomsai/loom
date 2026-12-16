"""Session search's meaning leg: vector search over loom.conversation_embeddings, ranked by
cosineDistance ascending, ties broken by recency. It returns keys, never text: session
search reads the page's turns whole (`server.knowledge.app.session_search`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from server.core.repo_base import _default_client
from server.core.vectors.search_settings import vector_search_settings
from server.identity.domain.read_scope import ReadFilters, scope_where
from server.knowledge.domain.conversations import ConversationRole
from server.knowledge.domain.session_reach import Reach, reach_sql
from server.knowledge.store.session_lexical import ms_text


class _CHClient(Protocol):
    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = ...,
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class ConversationVectorQuery:
    org: str
    namespace: str
    agent: str
    embedding_model: str
    query_vec: list[float]
    top_k: int
    # The request's read scope; its predicates ride every statement.
    scope: ReadFilters
    # The caller's session reach: whose turns it reads, and the retention window.
    reach: Reach
    # Only the caller's own sessions.
    mine: bool = False
    thread_id: str | None = None
    # Every session but this one.
    exclude_thread: str | None = None
    role: str | None = None
    run_id: str | None = None
    user_id: str | None = None
    # Only the turns a user saved through conversation.save_message.
    saved_only: bool = False
    # Max cosine distance kept (1 - min_similarity). Default 2.0 = no gate
    # (full distance range), so callers that don't set it are unaffected.
    max_distance: float = 2.0
    # Only the rows of a named session: '' and '-' name none.
    named_session: bool = False
    since: datetime | None = None
    until: datetime | None = None
    # Only these (thread_id, msg_id) turns: the ones holding a searched phrase.
    keys: list[tuple[str, str]] | None = None


@dataclass(frozen=True)
class ConversationHit:
    thread_id: str
    msg_id: str
    role: ConversationRole
    ts: datetime
    writer: str
    distance: float


async def vector_search(
    q: ConversationVectorQuery,
    *,
    ch: _CHClient | None = None,
) -> list[ConversationHit]:
    """The `top_k` nearest turns under `q`. Close-distance ties are ordered
    most-recent-first (ts DESC)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": q.org,
        "ns": q.namespace,
        "model": q.embedding_model,
        "q": q.query_vec,
        "lim": int(q.top_k),
        "maxd": float(q.max_distance),
    }
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "embedding_model = {model:String}",
        "embedding_dim > 0",
        "tombstoned_at IS NULL",
        # A compaction summary is embedded too; only what the user and assistant said is served.
        "role IN ('user', 'assistant')",
        # Inside the top-k statement, so a teammate's turns never take the page's places.
        reach_sql(q.reach, params, time_column="ts", mine=q.mine),
    ]
    # Relevance gate: drop rows beyond max_distance so a short query doesn't
    # return every thread in the namespace ranked by distance.
    where.append("cosineDistance(embedding, {q:Array(Float32)}) <= {maxd:Float64}")
    # Explicit agent filters to that agent; "*"/"-" spans all agents — mirrors
    # memory.search so an operator browse sees every agent's threads.
    if q.agent and q.agent not in ("*", "-"):
        where.append("agent = {agent:String}")
        params["agent"] = q.agent
    if q.thread_id:
        where.append("thread_id = {thread_id:String}")
        params["thread_id"] = q.thread_id
    if q.exclude_thread is not None:
        where.append("thread_id != {not_thread:String}")
        params["not_thread"] = q.exclude_thread
    if q.role:
        where.append("role = {role:String}")
        params["role"] = q.role
    if q.run_id is not None:
        where.append("run_id = {run_id:String}")
        params["run_id"] = q.run_id
    if q.user_id is not None:
        where.append("user_id = {user_id:String}")
        params["user_id"] = q.user_id
    where.extend(scope_where(q.scope, params))
    if q.saved_only:
        where.append("is_saved")
    if q.named_session:
        where.append("thread_id NOT IN ('', '-')")
    if q.since is not None:
        where.append("ts >= {since:DateTime64(3, 'UTC')}")
        params["since"] = ms_text(q.since)
    if q.until is not None:
        where.append("ts <= {until:DateTime64(3, 'UTC')}")
        params["until"] = ms_text(q.until)
    if q.keys is not None:
        where.append("(thread_id, msg_id) IN {keys:Array(Tuple(String, String))}")
        params["keys"] = q.keys

    # Single bare-distance sort key, ASC: a two-key sort (`ORDER BY distance
    # ASC, ts DESC`) disqualifies the query from CH's vector-search rewrite, so
    # the recency tie-break runs in Python below, where it costs nothing (top_k
    # rows, already distance-ordered by CH, and Python's sort is stable).
    rows = await ch.query_all(
        f"""
        SELECT thread_id, msg_id, role, ts, writer,
               cosineDistance(embedding, {{q:Array(Float32)}}) AS distance
        FROM loom.conversation_embeddings FINAL
        WHERE {" AND ".join(where)}
        ORDER BY distance ASC
        LIMIT {{lim:UInt32}}
        {vector_search_settings(limit=params["lim"], table="loom.conversation_embeddings")}
        """,
        params=params,
    )
    hits = [
        ConversationHit(
            thread_id=r["thread_id"],
            msg_id=r["msg_id"],
            role=r["role"],
            ts=r["ts"],
            writer=str(r.get("writer") or ""),
            distance=float(r["distance"]),
        )
        for r in rows
    ]
    # Recency breaks exact distance ties (newest first).
    hits.sort(key=lambda h: (h.distance, _ts_desc_key(h.ts)))
    return hits


def _ts_desc_key(ts: Any) -> float:
    """Negated epoch seconds so a plain ascending sort orders newest-first.

    `ts` arrives as a datetime from the CH driver, but tolerate a string or
    None rather than raising inside a sort comparator.
    """
    if isinstance(ts, datetime):
        return -ts.timestamp()
    try:
        return -datetime.fromisoformat(str(ts)).timestamp()
    except (TypeError, ValueError):
        return 0.0
