"""Raise when an answer shows that a field the call sent was not applied.

A server a release behind serves a call whose field it does not know: it answers 2xx
without it, names a top-level field in `ignored_args`, and drops a field of each bulk
entry without naming it. `loom.ops.APPLIED_FIELDS` names, per op, the fields to check and
the answer field only a server that applied each one sends. The transport checks every
2xx answer (`check_applied`). The Ruby, Rust and Go SDKs run the same rule, held to
`sdk/testdata/not_applied_vectors.json`."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from loom.errors import NotAppliedError, OlderReplicaError

#: The guard field: an answer that did not apply it raises `OlderReplicaError`.
GUARD_FIELD = "expected_revision"
#: The field a reply echoes with the audience it was read for.
AUDIENCE = "audience"
#: The request header that names the audience; an op whose row names `audience` counts
#: a non-blank one as an audience sent.
AUDIENCE_HEADER = "X-Loom-Audience"
# How `APPLIED_FIELDS` writes a field of each item of the request's `entries`.
_EACH = "entries[]."


def not_applied(answer: Mapping[str, Any], sent: Iterable[str]) -> list[str]:
    """The fields of `sent` the answer names in `ignored_args`, in `sent`'s order."""
    ignored = answer.get("ignored_args") or ()
    return [f for f in sent if f in ignored]


def audience_sent(headers: Mapping[str, str] | None) -> bool:
    """Whether the request carried a non-blank `X-Loom-Audience` header, named in any case."""
    key = AUDIENCE_HEADER.lower()
    return any(name.lower() == key and value.strip() for name, value in (headers or {}).items())


def _carries(payload: Mapping[str, Any], field: str) -> bool:
    if not field.startswith(_EACH):
        return payload.get(field) is not None
    name = field.removeprefix(_EACH)
    return any(
        isinstance(e, Mapping) and e.get(name) is not None for e in payload.get("entries") or ()
    )


def sent_fields(
    checked: Collection[str], payload: Mapping[str, Any], *, audience_header: bool = False
) -> list[str]:
    """The fields of `checked` the payload carries with a value: a top-level field present
    and not None; `entries[].f` when some entry carries `f` not None; `audience` also when
    the request carried a non-blank `X-Loom-Audience` header (`audience_header`)."""
    return [f for f in checked if _carries(payload, f) or (f == AUDIENCE and audience_header)]


def missing_fields(
    checked: Mapping[str, str],
    payload: Mapping[str, Any],
    answer: Mapping[str, Any],
    *,
    audience_header: bool = False,
) -> list[str]:
    """The sent fields of `checked` (`sent_fields`) the answer shows were not applied, in
    `checked`'s order: `ignored_args` names it (the bare name of `entries[].f`), or its
    proof field is absent or null. Each keeps its `entries[].` prefix."""
    ignored = answer.get("ignored_args") or ()
    return [
        f
        for f in sent_fields(checked, payload, audience_header=audience_header)
        if f.removeprefix(_EACH) in ignored or (checked[f] and answer.get(checked[f]) is None)
    ]


def not_applied_error(op: str, fields: Sequence[str], stored: bool) -> NotAppliedError:
    """The error for an answer of `op` that did not apply `fields` (bare names):
    `OlderReplicaError` when `expected_revision` is among them, else `NotAppliedError`
    with the message every Loom SDK prints. `stored` is True when the write stood."""
    names = tuple(fields)
    if GUARD_FIELD in names:
        return OlderReplicaError(
            f"{op}: stored without the expected_revision check by an older replica; read it back",
            names,
            stored,
        )
    done = "stored the write" if stored else "answered"
    return NotAppliedError(
        f"{op}: this server does not support {', '.join(names)}; it {done} without "
        f"{'it' if len(names) == 1 else 'them'}",
        names,
        stored,
    )


def check_applied(
    op: str,
    payload: Mapping[str, Any],
    answer: Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
    request_id: str = "",
    status: int = 0,
) -> None:
    """Raise when the answer shows a field of `loom.ops.APPLIED_FIELDS[op]` the request
    sent was not applied (`missing_fields`); `headers` are the headers the request went
    out with. `stored` is True for an op that is not read-only. The error carries the
    answer's `request_id` and HTTP `status`."""
    from loom.ops import APPLIED_FIELDS, OPS  # generated; imported lazily to keep import time low

    checked = APPLIED_FIELDS.get(op)
    if not checked:
        return
    missing = missing_fields(checked, payload, answer, audience_header=audience_sent(headers))
    if not missing:
        return
    err = not_applied_error(
        op, [f.removeprefix(_EACH) for f in missing], stored=not OPS[op].read_only
    )
    err.request_id = request_id
    err.status = status
    raise err
