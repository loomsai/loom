"""code.hook_events: a coding agent's code hook posts the local reads and searches it
checked. Each event is kept or dropped on its own; the kept ones are stamped with the
request's identity, digested where the namespace or the pattern calls for it, and written
in one waited insert, so the hook deletes what it posted only once it is stored."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Sequence
from typing import TypedDict

from server.code.api.models_hook_events import CodeHookEventsInput, CodeHookEventsOutput
from server.code.app.call_identity import code_call_identity
from server.code.app.common import record_hook_events, require_code_intel, resolve_code_identity
from server.code.app.spans import set_code_span_attributes
from server.code.domain.clients import HOOK_CLIENTS
from server.code.domain.hook_events import CodeHookEvent, validate_batch
from server.code.store.index import CodeRepo
from server.code.store.index.agent_use import hook_event_row
from server.core.datetimes import utc_now
from server.identity.app.namespace_classification import is_restricted_cached
from server.identity.app.restricted_access import digest_text
from server.memory.domain.sensitivity import reads_high
from server.settings import settings


async def handle_code_hook_events(input: CodeHookEventsInput) -> CodeHookEventsOutput:
    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    # A body that names no hook client, in any letter case, lets the request's declared
    # client decide, and a row names a hook client or `unknown`, never sdk, mcp or dashboard.
    ident = code_call_identity(
        body_client=input.client if input.client.lower() in HOOK_CLIENTS else "",
        body_session=input.session_id,
    )
    client = ident.client if ident.client in HOOK_CLIENTS else "unknown"
    if not settings.code_trace_log_enabled:
        dropped = Counter({"log_off": len(input.events)} if input.events else {})
        record_hook_events(client, decisions=Counter(), dropped=dropped)
        return CodeHookEventsOutput(recorded=0, dropped=len(input.events), dropped_reasons=dropped)
    batch = validate_batch(input.events, now=utc_now())
    restricted = is_restricted_cached(org, ns)
    rows = [
        hook_event_row(
            e,
            org=org,
            ns=ns,
            agent=input.agent or "-",
            user_id=input.user_id or "-",
            session_id=ident.session_id,
            client=client,
            actor=ident.actor,
            hook_version=input.hook_version,
            **_stored_text(e, restricted=restricted),
        )
        for e in batch.accepted
    ]
    if rows:
        token = batch_token(org, ns, ident.session_id, batch.accepted)
        await CodeRepo().insert_hook_events(rows, token=token)
    decisions: Counter[str] = Counter(e.decision for e in batch.accepted)
    record_hook_events(client, decisions=decisions, dropped=batch.dropped)
    set_code_span_attributes(kind="hook_events", results=len(rows), source=client)
    return CodeHookEventsOutput(
        recorded=len(rows),
        dropped=batch.dropped.total(),
        dropped_reasons=dict(batch.dropped),
    )


class _StoredText(TypedDict):
    path: str
    pattern: str
    redacted: bool


def _stored_text(e: CodeHookEvent, *, restricted: bool) -> _StoredText:
    """The event's path and pattern as stored. On a restricted namespace both become
    digests and the row says `redacted`; elsewhere a pattern that reads as a secret becomes
    its digest, behind the hook's own redaction."""
    if restricted:
        return {
            "path": digest_text(e.path) if e.path else "",
            "pattern": digest_text(e.pattern) if e.pattern else "",
            "redacted": True,
        }
    pattern = digest_text(e.pattern) if e.pattern and reads_high(e.pattern) else e.pattern
    return {"path": e.path, "pattern": pattern, "redacted": False}


def batch_token(org: str, ns: str, session_id: str, events: Sequence[CodeHookEvent]) -> str:
    """The insert_deduplication_token of a batch: a digest of where it goes and of its
    events' ids and times, in any order. A re-post of the same events names the same
    batch, so insert dedup drops it; one with more events is a new batch, whose repeated
    rows collapse on merge."""
    parts = [org, ns, session_id, *sorted(f"{e.event_id}:{e.ts_ms}" for e in events)]
    return "hook:" + hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:40]
