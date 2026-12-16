"""Raise when an answer shows that a field the call sent was not applied.

A server a release behind serves a call whose field it does not know: it answers 2xx
without it, names a top-level field in `ignored_args`, and drops a field of each bulk
entry without naming it. `loom.ops.APPLIED_FIELDS` names, per op, the fields to check and
the answer field only a server that applied each one sends. The transport checks every
2xx answer (`check_applied`)."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from loom.errors import NotAppliedError, OlderReplicaError

#: The guard field: an answer that did not apply it raises `OlderReplicaError`.
GUARD_FIELD = "expected_revision"
# How `APPLIED_FIELDS` writes a field of each item of the request's `entries`.
_EACH = "entries[]."


def not_applied(answer: Mapping[str, Any], sent: Collection[str]) -> list[str]:
    """The fields of `sent` the answer names in `ignored_args`, in `sent`'s order."""
    ignored = answer.get("ignored_args") or ()
    return [f for f in sent if f in ignored]


def _carries(payload: Mapping[str, Any], field: str) -> bool:
    if not field.startswith(_EACH):
        return payload.get(field) is not None
    name = field.removeprefix(_EACH)
    return any(
        isinstance(e, Mapping) and e.get(name) is not None for e in payload.get("entries") or ()
    )


def sent_fields(checked: Collection[str], payload: Mapping[str, Any]) -> list[str]:
    """The fields of `checked` the payload carries with a value: a top-level field present
    and not None; `entries[].f` when some entry carries `f` not None."""
    return [f for f in checked if _carries(payload, f)]


def check_applied(
    op: str,
    payload: Mapping[str, Any],
    answer: Mapping[str, Any],
    *,
    request_id: str = "",
    status: int = 0,
) -> None:
    """Raise when the answer shows a field of `loom.ops.APPLIED_FIELDS[op]` the payload
    sent was not applied: its proof field is absent or null, or `ignored_args` names it.
    `OlderReplicaError` when `expected_revision` is among them, else `NotAppliedError`;
    `stored` is True for an op that is not read-only. The error carries the answer's
    `request_id` and HTTP `status`."""
    from loom.ops import APPLIED_FIELDS, OPS  # generated; imported lazily to keep import time low

    checked = APPLIED_FIELDS.get(op)
    if not checked:
        return
    sent = sent_fields(checked, payload)
    ignored = not_applied(answer, sent)
    missing = [f for f in sent if f in ignored or (checked[f] and answer.get(checked[f]) is None)]
    if not missing:
        return
    stored = not OPS[op].read_only
    names = tuple(f.removeprefix(_EACH) for f in missing)
    err: NotAppliedError
    if GUARD_FIELD in names:
        err = OlderReplicaError(
            f"{op}: stored without the expected_revision check by an older replica; read it back",
            names,
            stored,
        )
    else:
        done = "stored the write" if stored else "answered"
        err = NotAppliedError(
            f"{op}: this server does not support {', '.join(names)}; it {done} without "
            f"{'it' if len(names) == 1 else 'them'}",
            names,
            stored,
        )
    err.request_id = request_id
    err.status = status
    raise err
