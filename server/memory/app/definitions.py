"""memory.definitions.list: a namespace's shared definitions and whether each is governed."""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

import server.memory.store as memory_repo
from server.core.ch import caller_shaped, sequential_reads
from server.core.datetimes import naive_utc_now, to_naive_utc, utc_now
from server.core.hashing import served_content_sha256
from server.core.past_time import (
    Gap,
    Instants,
    bound_time,
    build_coverage,
    kind_coverage,
    resolve_instants,
)
from server.core.read_envelope import Coverage
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_lifecycle import (
    DefinitionEntry,
    LostName,
    MemoryDefinitionsListInput,
    MemoryDefinitionsListOutput,
)
from server.memory.app import past_time
from server.memory.app.past_time import KeyAnswer, PastRead, SharedSet
from server.memory.app.sensitivity_level import decoded_text, detect_level
from server.memory.domain.copy_rules import served_reviewed
from server.memory.domain.definition_check import (
    LapseReason,
    SharedDefinition,
    Source,
    copy_lapse,
    lost_names,
    sensitivity_lapse,
    source_lapse,
)
from server.memory.domain.definitions import DEFINITION_KEY_PREFIX, written_names
from server.memory.store import past_time as past_time_store
from server.memory.store import shared as shared_repo
from server.memory.store.rows import MemoryRow
from server.settings import settings


async def handle_memory_definitions_list(
    input: MemoryDefinitionsListInput,
) -> MemoryDefinitionsListOutput:
    org, namespace = input.org, input.namespace
    ceiling = settings.memory_shared_definitions_max
    instants = resolve_instants(known_as_of=input.known_as_of, now=utc_now())
    if instants is not None:
        return await _list_at(org, namespace, ceiling, instants)
    rows = await shared_repo.definition_rows(org, namespace, ceiling)
    listed = [_shared(r) for r in rows[:ceiling]]
    reasons = {d.memory_key: copy_lapse(d, org=org, namespace=namespace) for d in listed}
    reasons.update(
        await source_reasons(org, namespace, [d for d in listed if reasons[d.memory_key] is None])
    )
    lost = lost_names([d for d in listed if reasons[d.memory_key] is None])
    entries = [_entry(d, reasons[d.memory_key], lost) for d in listed]
    entries += [
        DefinitionEntry(memory_key=r["memory_key"], promoted_at=r["promoted_at"], capped=True)
        for r in rows[ceiling:]
    ]
    return MemoryDefinitionsListOutput(
        count=int(rows[0]["total"]) if rows else 0, ceiling=ceiling, definitions=entries
    )


async def _list_at(
    org: str, namespace: str, ceiling: int, instants: Instants
) -> MemoryDefinitionsListOutput:
    """The definitions the namespace shared at the record bound, graded against their
    sources as they stood then, with what the answer covers.

    The copies are the shared copies a read at the bound serves (`past_time.shared_at`:
    the history's row of each key at the bound, behind the head check), and the source
    of each copy `copy_lapse` passes is read at the bound as a read by key reads it
    (`past_time.read_keys`), so the guards of both apply: the erasure fence, the head
    checks, the retention window, the refusal probe and the label check (a source that
    is `high` in any version, a later one included, lapses, as `sensitive` when no other
    reason lapses it first). A copy a redaction scrubbed is not listed. A copy whose text
    matches a deletion is listed by its key with no term and no verdict. Under the
    Postgres authority the read first waits at the barrier `memory.history` waits at.
    The same functions grade the copies as with no time field, with the bound as now."""
    started_s = int(time.time())
    await past_time._admit(org, namespace)
    shared = await past_time.shared_at(
        org, namespace, instants.record_ns, prefix=DEFINITION_KEY_PREFIX
    )
    pairs = [(copy.memory_key, copy.version) for copy in shared.copies.values()]
    with sequential_reads(), caller_shaped():
        rows = await past_time_store.definition_rows_at(org, namespace, pairs, ceiling)
    # After the content statement: an erasure that started during it is seen.
    if await past_time.shared_fenced(org, namespace, started_s):
        shared, rows = past_time.SharedSet(), []
    held = {str(r["memory_key"]): (shared.copies[str(r["memory_key"])], r) for r in rows[:ceiling]}
    refused = await past_time._shared_refused(org, namespace, held) if held else set()
    listed = [_shared(r) for key, (_, r) in held.items() if key not in refused]
    reasons = {d.memory_key: copy_lapse(d, org=org, namespace=namespace) for d in listed}
    # A copy that lapses alone has no source read: the gaps of a read no grade uses
    # would make the answer incomplete.
    passed = [d for d in listed if reasons[d.memory_key] is None]
    sources = (
        await past_time.read_keys(
            org,
            namespace,
            ("-", "-", "-"),
            [d.memory_key for d in passed],
            instants,
            widen=False,
            admitted=True,
        )
        if passed
        else None
    )
    at = to_naive_utc(bound_time(instants.record_ns))
    read_before = 0  # characters graded so far, so a long run yields to the loop
    for d in passed:
        answer = None if sources is None else sources.answers.get(d.memory_key)
        reason = _reason_at(d, answer, at)
        if reason is None and answer is not None and answer.row is not None:
            text = await decoded_text(answer.row.value)
            level = await detect_level(text, read_before=read_before)
            read_before += len(text)
            reason = sensitivity_lapse(answer.sensitivity, level)
        reasons[d.memory_key] = reason
    lost = lost_names([d for d in listed if reasons[d.memory_key] is None])
    by_key = {d.memory_key: d for d in listed}
    entries = [
        _entry(by_key[key], reasons[key], lost)
        if key in by_key
        else DefinitionEntry(memory_key=key, promoted_at=r["promoted_at"])
        for key, (_, r) in held.items()
    ]
    entries += [
        DefinitionEntry(memory_key=r["memory_key"], promoted_at=r["promoted_at"], capped=True)
        for r in rows[ceiling:]
    ]
    return MemoryDefinitionsListOutput(
        count=int(rows[0]["total"]) if rows else 0,
        ceiling=ceiling,
        definitions=entries,
        coverage=_coverage_at(instants, namespace, shared, sources),
    )


def _reason_at(d: SharedDefinition, answer: KeyAnswer | None, at: datetime) -> LapseReason | None:
    """Why `d` is not governed given what its source answers at the record bound, or
    None. A source the guards withhold, or that held no version then, is `gone`."""
    if answer is None or answer.row is None or answer.refused:
        return "gone"
    reason = source_lapse(d, _source(answer.row), now=at)
    if reason is None and answer.verdict != "value":
        return "ended" if answer.verdict == "ended" else "not_active"
    return reason


def _coverage_at(
    instants: Instants, namespace: str, shared: SharedSet, sources: PastRead | None
) -> Coverage:
    """What a list of definitions at a record bound covers: the shared copies with
    where their history starts and their gaps, and the sources read from the memory
    history with the gaps of that read."""
    gaps = shared.gaps()
    if not instants.settled and not shared.pending:
        gaps.append(Gap(kind="shared", reason="pending"))
    memory = kind_coverage("memory")
    retention_days = None
    if sources is not None:
        # a read of the memory history names the memory kind first
        assert sources.coverage.kinds
        memory = sources.coverage.kinds[0]
        gaps += [gap for gap in sources.coverage.gaps if gap.kind == "memory"]
        retention_days = sources.coverage.retention_days
    return build_coverage(
        instants,
        namespace=namespace,
        kinds=[shared.kind(), memory],
        gaps=gaps,
        todays=["access"],
        retention_days=retention_days,
    )


async def source_reasons(
    org: str,
    namespace: str,
    definitions: list[SharedDefinition],
    *,
    strong: bool = True,
    max_value_chars: int | None = None,
    reviewed: dict[str, bool] | None = None,
) -> dict[str, LapseReason | None]:
    """Why each of `definitions` (copies `copy_lapse` passed) is not governed given its
    source, read from the memory authority, or None when it is governed. `strong` reads
    ClickHouse with sequential consistency. An optional body's `max_value_chars` budget
    raises TimeoutError before oversized sources are hydrated or hashed. `reviewed`, when
    given, gains for each definition key whether the source head read here is one a
    search that keeps reviewed rows only serves (`copy_rules.served_reviewed`)."""
    heads = await memory_repo.get_many_by_keys(
        memory_repo.Identity(org=org, namespace=namespace, agent="-"),
        [d.memory_key for d in definitions],
        scope=WHOLE_NAMESPACE,
        strong=strong,
        max_value_chars=max_value_chars,
    )
    by_key = {h.memory_key: h for h in heads}
    now = naive_utc_now()
    reasons: dict[str, LapseReason | None] = {}
    read_before = 0  # characters graded so far, so a long run yields to the loop
    for d in definitions:
        head = by_key.get(d.memory_key)
        source = _source(head) if head is not None else None
        if reviewed is not None:
            reviewed[d.memory_key] = head is not None and served_reviewed(head)
        reason = source_lapse(d, source, now=now)
        if reason is None and head is not None:  # a governed copy has a head
            # The value itself is graded, whatever its label: an import or a restore
            # leaves the label empty.
            text = await decoded_text(head.value)
            level = await detect_level(text, read_before=read_before)
            read_before += len(text)
            reason = sensitivity_lapse(head.sensitivity, level)
        reasons[d.memory_key] = reason
    return reasons


def _shared(row: dict[str, Any]) -> SharedDefinition:
    return SharedDefinition(
        memory_key=row["memory_key"],
        value=json.loads(row["value"]),  # every shared value is written as JSON
        promoted_from=tuple(row["promoted_from"]),
        promoted_at=row["promoted_at"],
        promotion_event=str(row["promotion_event"]),
    )


def _source(head: MemoryRow) -> Source:
    return Source(
        status=head.status,
        invalid_at=head.invalid_at,
        expires_at=to_naive_utc(head.expires_at),
        valid_to=to_naive_utc(head.valid_to),
        served_sha256=served_content_sha256(head.value),
    )


def _entry(
    d: SharedDefinition, reason: LapseReason | None, lost: dict[str, list[tuple[str, str]]]
) -> DefinitionEntry:
    names = written_names(d.value)
    return DefinitionEntry(
        memory_key=d.memory_key,
        promoted_at=d.promoted_at,
        term=names[0] if names else None,
        aliases=names[1:],
        verdict="governed" if reason is None else "lapsed",
        lapse_reason=reason,
        lost=[LostName(name=n, winner=w) for n, w in lost.get(d.memory_key, [])],
    )
