"""memory.evidence and memory.provenance: the sources a memory rests on, and
how each entered memory."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any

from server.core import pg
from server.identity.app.request_scope import request_scope
from server.identity.app.restricted_access import reads_named_namespace
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.knowledge.app import thread_heads
from server.knowledge.app.conversations import readable_threads
from server.memory.api.models_lifecycle import (
    MemoryEvidenceInput,
    MemoryEvidenceItem,
    MemoryEvidenceOutput,
    MemoryProvenanceInput,
    MemoryProvenanceLink,
    MemoryProvenanceOutput,
)
from server.memory.app import evidence_turns
from server.memory.app.decision_trust import apply_page_trust
from server.memory.app.provenance import writer_actor
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.provenance import classify_trace
from server.memory.store.reads import WILDCARD_KEY_ORDER
from server.observability import audit as _audit
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape

log = logging.getLogger(__name__)

# What `memory.provenance` calls each kind of source; an `app` trace and one of no
# convention are labelled from their own text.
_SOURCE_LABELS = {
    "manual": "Added manually",
    "conversation": "From a conversation",
    "learning": "From a reviewed learning",
    "run": "From a run",
    "contrast": "From two sessions compared",
    "document": "From an imported document",
    "extracted": "Extracted from messages",
    "observed": "Captured from tool activity",
    "consolidated": "Consolidated from other memories",
}


def _source_label(kind: str, source_trace: str, refs: tuple[str, ...]) -> str:
    """The words for a source of `kind` stated by `source_trace`, which names `refs`. An
    `app` trace and a `memory` one are labelled from the writer's text, which the answer
    serves as written too."""
    trace = source_trace.strip()
    if kind == "app":
        scheme, _, rest = trace.partition("://")
        return f"{scheme} · {rest}" if rest else scheme
    if kind == "memory":
        namespace, _, key = (refs[0] if refs else "").partition("/")
        return f"From {namespace} · {key}" if key else "From a memory of another namespace"
    return _SOURCE_LABELS.get(kind, trace)


async def _copy_source(
    org: str, namespace: str, memory_id: str, scope: ReadFilters
) -> tuple[bool, str]:
    """Whether the answer may name `namespace`, the one a copy came from, and the key of
    its memory `memory_id` while that is live there. Only a reader of `namespace` is told
    its name: a restricted namespace is answered to anyone else as a name that does not
    exist. A failed read names nothing, and `degraded` says so."""
    import server.memory.store as memory_repo

    if not (namespace and memory_id):
        return False, ""
    try:
        if not await reads_named_namespace(
            org, namespace, op="memory.provenance", transport="provenance"
        ):
            return False, ""
        source = await memory_repo.get_by_id(
            memory_id, scope=scope, org=org, namespace=namespace, fresh=True
        )
    except Exception as e:  # noqa: BLE001 — a copy's source is a hint; the rest of the answer is served
        log.warning("memory.provenance: copy source unread: %s: %s", type(e).__name__, e)
        degradations.partial("memory.provenance", "copied_unread", e)
        return False, ""
    return True, source.memory_key if source is not None else ""


_EVIDENCE_SCOPE_BY_SUPPORT = {
    "extracted_from": "cited",
    "lexical_support": "lexical",
    "window": "window",
    # consolidation lineage: evidence_id is a SOURCE MEMORY id
    "derived_from": "derived",
}


def evidence_scope(support_type: str, char_start: int, char_end: int, n_links: int) -> str:
    """Scope a belief-source link implies.

    `extracted_from` is a citation only when it carries a span or the memory has few links;
    older rows linked the whole window under `extracted_from` with zero-length spans, and
    those must read as `window` or an integrity measure counts them as citations."""
    scope = _EVIDENCE_SCOPE_BY_SUPPORT.get(support_type or "", "other")
    if scope == "cited" and char_end <= char_start and n_links > 3:
        return "window"
    return scope


async def _belief_links(
    ch: Any, input: MemoryEvidenceInput, memory_id: str
) -> list[dict[str, Any]]:
    """The belief-source links of the row the read resolved. Versioned, not FINAL: one
    row per link, latest wins. Keyed on the key, which another user's row can share, so
    the read keeps the links of `memory_id` alone."""
    params: dict[str, Any] = {
        "o": input.org,
        "n": input.namespace,
        "k": input.memory_key,
        "mid": memory_id,
    }
    links: list[dict[str, Any]] = await ch.query_all(
        "SELECT toString(evidence_id) AS eid, argMax(support_type, created_at) AS support_type, "
        "argMax(char_start, created_at) AS char_start, argMax(char_end, created_at) AS char_end, "
        "min(created_at) AS first_seen, argMax(tombstoned_at, created_at) AS tomb_latest "
        "FROM loom.memory_belief_sources "
        "WHERE org = {o:String} AND namespace = {n:String} AND memory_key = {k:String} "
        "AND memory_id = {mid:UUID} "
        "GROUP BY evidence_id HAVING tomb_latest IS NULL "
        "ORDER BY first_seen, evidence_id LIMIT 1000",
        params,
    )
    return links


# Its own function, so handle_memory_evidence stays under the function-length gate.
async def _audit_sensitive_read(input: MemoryEvidenceInput, memory_id: str) -> None:
    """The `memory.sensitive_read` audit row, noted as the "audited" budget shape."""
    note_budget_shape("audited")
    await _audit.emit(
        "memory.sensitive_read",
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor(input.agent),
        subject={"memory_key": input.memory_key, "memory_id": memory_id},
    )


async def _key_head(
    ch: Any, input: MemoryEvidenceInput, scope: ReadFilters
) -> dict[str, Any] | None:
    """The live row of the key under a concrete agent with a `*` user or session, as
    memory.list accepts: every axis but a `*` one, '-' matched as written. Extracted
    memories carry the extraction's session_id, which a caller auditing a namespace does
    not know. Still inside the read scope. Several identities may hold the key: the row a
    key read with an open axis serves answers (`WILDCARD_KEY_ORDER`)."""
    params: dict[str, Any] = {"o": input.org, "n": input.namespace, "k": input.memory_key}
    axes = ""
    for column, value in (
        ("agent", input.agent),
        ("user_id", input.user_id),
        ("session_id", input.session_id),
    ):
        if value != "*":
            axes += f" AND {column} = {{{column}:String}}"
            params[column] = value
    hit = await ch.query_all(
        "SELECT toString(memory_id) AS mid, value, sensitivity, memory_type, agent, user_id, "
        "session_id, source_resource_id FROM loom.memory FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND memory_key = {k:String} "
        "AND tombstoned_at IS NULL"
        + axes
        + scope_and(scope, params)
        + f" ORDER BY {WILDCARD_KEY_ORDER} LIMIT 1",
        params,
    )
    if not hit:
        return None
    return {
        **hit[0],
        "memory_id": str(hit[0].get("mid") or ""),
        "namespace": input.namespace,
        "memory_key": input.memory_key,
    }


async def handle_memory_evidence(input: MemoryEvidenceInput) -> MemoryEvidenceOutput:
    """The turns a memory was extracted from, with spans and link scope.

    No join under FINAL: the belief-source links for the key, the evidence rows
    they point at, then the live recorded turns of those rows' sessions.
    Identity-scoped like `memory.provenance`; a key outside the caller's
    namespace is `found=False`."""
    import server.memory.store as memory_repo
    from server.core.ch import get_client as _get_client

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    scope = request_scope()
    row = await memory_repo.get_by_key(identity, input.memory_key, fresh=True, scope=scope)
    ch = _get_client()
    memory_id = str(getattr(row, "memory_id", "") or "") if row is not None else ""
    # The row a decision's trust fields are read from: the key's head, or its wildcard hit.
    trust_row: Any = row
    value: Any = row.value if row is not None else None
    sensitivity = row.sensitivity if row is not None else ""
    # Under the `*` agent, get_by_key already read the key with these axes.
    if row is None and input.agent != "*" and "*" in (input.session_id, input.user_id):
        hit = await _key_head(ch, input, scope)
        if hit is not None:
            memory_id, value, trust_row = hit["memory_id"], hit.get("value"), hit
            sensitivity = str(hit.get("sensitivity") or "")
    if row is None and not memory_id:
        return MemoryEvidenceOutput(found=False)
    links = await _belief_links(ch, input, memory_id)
    n_links = len(links)
    counts = {"cited": 0, "lexical": 0, "window": 0, "derived": 0}
    scoped: list[tuple[dict[str, Any], str]] = []
    for link in links:
        sc = evidence_scope(
            str(link.get("support_type") or ""),
            int(link.get("char_start") or 0),
            int(link.get("char_end") or 0),
            n_links,
        )
        if sc in counts:
            counts[sc] += 1
        scoped.append((link, sc))
    page = scoped[: int(input.limit)]
    ids = [str(link["eid"]) for link, sc in page if sc != "derived"]
    src_ids = [str(link["eid"]) for link, sc in page if sc == "derived"]
    ev_by_id = await evidence_turns.evidence_rows(ch, input, ids, scope)
    if src_ids:
        # A derived row (consolidation) cites the memories it compressed; the "evidence" is
        # their text, which is what a drift audit of the derived row compares against.
        src_params: dict[str, Any] = {"o": input.org, "n": input.namespace, "ids": src_ids}
        src_rows = await ch.query_all(
            "SELECT toString(memory_id) AS eid, memory_key, value, created_at AS observed_at "
            "FROM loom.memory FINAL "
            "WHERE org = {o:String} AND namespace = {n:String} "
            "AND memory_id IN {ids:Array(UUID)} AND tombstoned_at IS NULL "
            # a cited memory that is high is readable by key only
            "AND sensitivity != 'high'" + scope_and(scope, src_params),
            src_params,
        )
        for r in src_rows:
            val = r.get("value")
            text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
            ev_by_id[str(r.get("eid"))] = {
                "role": "memory",
                "observed_at": r.get("observed_at"),
                "content": f"[{r.get('memory_key', '')}] {text}",
            }
    items: list[Any] = []
    for link, sc in page:
        ev = ev_by_id.get(str(link["eid"]), {})
        content = str(ev.get("content") or "")
        cs, ce = int(link.get("char_start") or 0), int(link.get("char_end") or 0)
        span = content[cs:ce] if 0 <= cs < ce <= len(content) else ""
        items.append(
            MemoryEvidenceItem(
                evidence_id=str(link["eid"]),
                support_type=str(link.get("support_type") or ""),
                scope=sc,  # type: ignore[arg-type]
                role=str(ev.get("role") or ""),
                observed_at=ev.get("observed_at"),
                content=content[:600],
                char_start=cs,
                char_end=ce,
                span=span,
                **evidence_turns.item_fields(ev),
            )
        )
    items.sort(
        key=lambda it: (it.observed_at is None, it.observed_at or datetime.min, it.evidence_id)
    )
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if sensitivity == "high":
        # A key read of a 'high' row is audited, as memory.get audits it,
        # once the answer is built.
        await _audit_sensitive_read(input, memory_id)
    out = MemoryEvidenceOutput(
        found=True,
        memory_key=input.memory_key,
        memory_id=memory_id,
        value=text[:2000],
        items=items,
        truncated=n_links > len(page),
        cited=counts["cited"],
        lexical=counts["lexical"],
        window=counts["window"],
        derived=counts["derived"],
    )
    if trust_row is not None:
        await apply_page_trust(input.org, [(out, trust_row)])
    return out


async def _live_thread(
    input: MemoryProvenanceInput, thread_id: str, scope: ReadFilters
) -> tuple[bool, str]:
    """Whether the source conversation is live for the caller, and its title. A deleted or
    erased conversation is not retained, and one outside the caller's read scope or session
    reach is not the caller's to open: neither makes the link live nor hands back the
    title. A failed directory or thread read makes no link live either, and `degraded`
    names it."""
    from server.core.ch import get_client as _get_client

    if not thread_id:
        return False, ""
    try:
        if not await readable_threads(input.org, input.namespace, [thread_id], scope):
            return False, ""
        if pg.enabled():
            return True, await thread_heads.head_title(input.org, input.namespace, thread_id)
        tt = await _get_client().query_one(
            "SELECT title FROM loom.conversation_threads FINAL "
            "WHERE org = {o:String} AND namespace = {n:String} "
            "AND thread_id = {t:String} AND tombstoned_at IS NULL LIMIT 1",
            {"o": input.org, "n": input.namespace, "t": thread_id},
        )
    except Exception as e:  # noqa: BLE001 — a thread link is a hint; the rest of the answer is served
        log.warning("memory.provenance: thread unread: %s: %s", type(e).__name__, e)
        degradations.partial("memory.provenance", "thread_unread", e)
        return False, ""
    return True, (tt or {}).get("title", "") or ""


async def handle_memory_provenance(
    input: MemoryProvenanceInput,
) -> MemoryProvenanceOutput:
    """Resolve where a memory came from, for user-facing provenance.

    Classifies the memory's source_trace and — for conversation-sourced memories
    — checks whether the source transcript is still retained (recording may be
    off per-namespace, or the conversation deleted), so the
    UI offers a live link only when it will actually resolve rather than
    dead-ending.
    """
    import server.memory.store as memory_repo
    from server.core.ch import get_client as _get_client

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    scope = request_scope()
    row = await memory_repo.get_by_key(identity, input.memory_key, fresh=True, scope=scope)
    if row is None:
        return MemoryProvenanceOutput(found=False)

    source_trace = trace_body(getattr(row, "source_trace", ""))
    source = classify_trace(source_trace)
    thread_id = source.refs[0] if source.kind == "conversation" and source.refs else ""
    copied_from = getattr(row, "cross_promoted_from_namespace", "") or ""
    copied_id = str(getattr(row, "cross_promoted_from_memory_id", "") or "")

    # The thread check, the copy's source and the edge read are independent: read side
    # by side.
    ch2 = _get_client()
    (thread_exists, thread_title), copy, edge_rows = await asyncio.gather(
        _live_thread(input, thread_id, scope),
        _copy_source(input.org, copied_from, copied_id, scope),
        # Authored derivation edges (memory.link → loom.operator_edges), both ways.
        ch2.query_all(
            "SELECT from_key, to_key, relation, label, explanation, evidence, "
            "confidence, author, run_id FROM loom.operator_edges FINAL "
            "WHERE org = {o:String} AND namespace = {n:String} "
            "AND (from_key = {k:String} OR to_key = {k:String}) "
            "AND tombstoned_at IS NULL "
            "ORDER BY created_at DESC LIMIT 50",
            {"o": input.org, "n": input.namespace, "k": input.memory_key},
        ),
    )
    copy_named, copied_key = copy
    links = [
        MemoryProvenanceLink(
            direction="out" if r.get("from_key") == input.memory_key else "in",
            memory_key=(
                r.get("to_key") if r.get("from_key") == input.memory_key else r.get("from_key")
            )
            or "",
            relation=r.get("relation", "") or "",
            label=r.get("label", "") or "",
            explanation=r.get("explanation", "") or "",
            evidence=[str(e) for e in (r.get("evidence") or [])],
            # Float32 on disk: round so 0.9 reads back as 0.9, not 0.8999999761.
            confidence=(
                round(float(r["confidence"]), 4) if r.get("confidence") is not None else 1.0
            ),
            author=r.get("author", "") or "",
            run_id=r.get("run_id", "") or "",
        )
        for r in edge_rows
    ]

    return MemoryProvenanceOutput(
        found=True,
        source_resource_id=row.source_resource_id,
        links=links,
        source_trace=source_trace,
        source_kind=source.kind,
        source_label=_source_label(source.kind, source_trace, source.refs),
        thread_id=thread_id,
        thread_exists=thread_exists,
        thread_title=thread_title,
        agent=getattr(row, "agent", "") or "",
        session_id=getattr(row, "session_id", "") or "",
        run_id=getattr(row, "run_id", "") or "",
        written_at=str(getattr(row, "created_at", "") or ""),
        actor=getattr(row, "actor", "") or "",
        source_class=getattr(row, "source_class", "") or "",
        copied_from_namespace=copied_from if copy_named else "",
        copied_from_memory_id=copied_id if copy_named else "",
        copied_from_key=copied_key,
    )
