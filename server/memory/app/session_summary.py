"""Session digests built only from authoritative, committed facts."""

from __future__ import annotations

from typing import Any

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now, parse_iso_dt
from server.embedding import get_embedder
from server.embedding._provider import MalformedEmbedding
from server.embedding.documents import document_vector
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain.sensitivity import value_reads_high
from server.memory.domain.summary_provenance import render_summary, source_text
from server.observability.genai import staged
from server.settings import settings

_SESSION_SUMMARY_MAX_KEY_FACTS = 6


async def _digest_sources(
    input: Any, state: Any, ch: Any, identity: tuple[str, ...], embedding_model: str
) -> tuple[list[str], list[str], bool]:
    """The source keys and fact texts of the session's digest after this call, and
    whether the stored digest already holds exactly them: the keys of the stored digest
    first, each read again under the session's identity, then this call's committed
    rows, to the fact and character caps. A session handed off in several calls
    therefore ends with the digest one call holding all of it builds: its earliest
    facts. A call that names no session has no session's digest to keep and builds its
    own."""
    import server.memory.store as memory_repo
    from server.memory.store.summary_sources import stored_session_digest

    keys: list[str] = []
    facts: list[str] = []
    cap = int(settings.memory_session_digest_max_input_chars)
    if cap == 0:
        cap = 3000  # Zero selects the documented built-in character budget.
    cap = max(500, cap)

    def take(source: Any) -> None:
        text = source_text(source, now=naive_utc_now())
        if source.memory_key in keys or not text or len(render_summary([*facts, text])) > cap:
            return
        keys.append(source.memory_key)
        facts.append(text)

    stored_keys: list[str] = []
    stored_facts: list[str] = []
    if identity[2] != "-":
        stored_keys, stored_facts, heads = await stored_session_digest(
            ch,
            org=input.org,
            namespace=input.namespace,
            agent=identity[0],
            user_id=identity[1],
            session_id=identity[2],
            embedding_model=embedding_model,
            # A JSON string may use two UTF-16 escapes per code point, plus its quotes.
            max_value_chars=12 * cap + 2,
        )
        for key in stored_keys[:_SESSION_SUMMARY_MAX_KEY_FACTS]:
            if key in heads:
                take(heads[key])
    for written in state.written:
        if len(facts) >= _SESSION_SUMMARY_MAX_KEY_FACTS:
            break
        memory_id = str(written.get("memory_id") or "")
        version = int(written.get("version") or 0)
        if not memory_id or not version:
            continue
        source = await memory_repo.get_by_id(
            memory_id,
            org=input.org,
            namespace=input.namespace,
            scope=WHOLE_NAMESPACE,
            ch=ch,
            strong=True,
            fresh=True,
            include_usage_totals=False,
        )
        if source is None or int(source.version) != version:
            continue
        if (source.agent or "-", source.user_id or "-", source.session_id or "-") == identity:
            take(source)
    return keys, facts, bool(keys) and keys == stored_keys and facts == stored_facts


@staged("session_summary")
async def _write_session_summary(input: Any, state: Any) -> None:
    """Persist an extractive digest with enough lineage to reconstruct every byte."""
    import server.memory.store as memory_repo
    from server.memory.app.digest_chain import link_digest
    from server.memory.store.summary_sources import (
        insert_verified_summaries,
        refuse_blacklisted_summary,
    )

    # A call that wrote nothing changes no digest.
    if not state.written:
        return
    ch = get_client()
    identity = tuple(
        str(getattr(input, axis, "-") or "-") for axis in ("agent", "user_id", "session_id")
    )
    embedder = get_embedder()
    keys, facts, stored = await _digest_sources(input, state, ch, identity, embedder.model_name)
    if not facts:
        return
    summary = render_summary(facts)
    if value_reads_high(summary):
        return
    if stored:
        # Nothing to embed, write or link. A blacklist pattern added since the digest
        # was stored refuses it here as it refuses the write of a changed one.
        await refuse_blacklisted_summary(input.org, input.namespace, summary, facts)
        return
    try:
        embedding = await document_vector(embedder, summary, path="memory")
    except MalformedEmbedding:
        return
    row = memory_repo.build_session_summary_row(
        org=input.org,
        namespace=input.namespace,
        agent=identity[0],
        user_id=identity[1],
        session_id=identity[2],
        run_id=str(getattr(input, "run_id", "") or "-"),
        summary_text=summary,
        summary_embedding=embedding,
        embedding_model=embedder.model_name,
        embedding_dim=len(embedding),
        key_facts=facts,
        derived_from=keys,
        valid_at=parse_iso_dt(getattr(state, "observation_date", None)),
        created_at=naive_utc_now(),
    )
    if not await insert_verified_summaries(ch, [row]):
        return
    await link_digest(
        ch,
        org=input.org,
        namespace=input.namespace,
        agent=identity[0],
        user_id=identity[1],
        session_id=identity[2],
        at=row.get("valid_at") or row["created_at"],
    )
