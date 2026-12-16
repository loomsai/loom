"""memory.apply and memory.sweep_expired: the writes that can touch more than one
row (wire models in server/memory/api/models_crud.py)."""

from __future__ import annotations

from typing import Any

from server.memory.api.models_apply import MemoryApplyInput, MemoryApplyOutput
from server.memory.api.models_crud import MemorySweepExpiredInput, MemorySweepExpiredOutput


async def handle_memory_sweep_expired(inp: MemorySweepExpiredInput) -> MemorySweepExpiredOutput:
    from server.memory.app.expiry import ExpiryConfig, run_pass
    from server.settings import settings as _settings

    res = await run_pass(
        ExpiryConfig(
            batch_size=inp.limit,
            demote_factor=_settings.memory_expiry_demote_factor,
            demote_floor=_settings.memory_expiry_demote_floor,
            org_filter=inp.org,
            namespace_filter=inp.namespace,
            dry_run=inp.dry_run,
        )
    )
    return MemorySweepExpiredOutput(**res.as_dict())


def apply_audit_subject(input: MemoryApplyInput, response: Any) -> dict[str, Any]:
    """What a memory.apply's audit row records: the input as the default subject shapes
    it, with `target.rows` kept as sent (each key and its version as decimal text). The
    default hashes a list of objects whole, which would name no row."""
    from server.observability import audit

    subject = audit.input_subject(input)
    if input.target.rows:
        subject["target"]["rows"] = [
            {"memory_key": ref.memory_key, "version": str(ref.version)} for ref in input.target.rows
        ]
    return subject


async def handle_memory_apply(inp: MemoryApplyInput) -> MemoryApplyOutput:
    from server.memory.app.apply import apply_named, apply_one, resolve

    rows, truncated = await resolve(inp)
    out = MemoryApplyOutput(
        action=inp.action,
        dry_run=inp.dry_run,
        target=inp.target.kind,
        matched=len(rows),
        truncated=truncated,
    )
    if inp.target.rows:
        # Every row named, in the order sent, a key with no live head included.
        heads = {row.memory_key: row for row in rows}
        for ref in inp.target.rows:
            out.rows.append(await apply_named(heads.get(ref.memory_key), ref, inp))
    else:
        for row in rows:
            out.rows.append(await apply_one(row, inp))
    for r in out.rows:
        if r.status == "applied":
            out.applied += 1
        elif r.status == "would_apply":
            out.would_apply += 1
        elif r.status == "refused":
            out.refused += 1
        elif r.status == "noop":
            out.noop += 1
        else:
            out.failed += 1
        out.protected.pinned += r.pinned
        out.protected.verified += r.verified
        out.protected.has_files += r.has_files
    return out
