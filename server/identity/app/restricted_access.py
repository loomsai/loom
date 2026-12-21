"""What a request against a restricted namespace leaves behind.

Three writers run after a request is admitted (by the op gate, or by a raw
route's own check) and would otherwise record what the check protected: the
agent_events argument projection (query / question text), the
code_search_trace row (query text, returned paths) and the audit ledger,
which otherwise records nothing for a plain read. For a restricted namespace
the first two keep identifiers and digests and drop the text, and the third
gains one row per request, or per granted namespace for a token mint — the
same shape as `memory.sensitive_read`, per request rather than per row.

Those writers check `is_restricted_cached`: synchronous, no I/O, answered
from the snapshot the caller's own authorization (or classification read)
filled a moment earlier in the same request.

A stored reference to another namespace (a copy's source, a citation, a stated
source) is named in an answer only to a caller who reads that namespace as a
viewer, whether it is restricted or not: `reads_named_namespace` asks for one
name and `named_namespaces` for several. Both make the viewer check, which can
read the caller's grants, and a restricted namespace that passes leaves the
audit row a read of it leaves.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Iterable
from typing import Any

from server.core.background import register_deferred_task

log = logging.getLogger(__name__)

EVENT_TYPE = "namespace.restricted_access"


def digest_text(text: str) -> str:
    """`sha256:<hex>` of the text — what a restricted trace stores in place
    of the query, so repeats are still countable."""
    return "sha256:" + hashlib.sha256((text or "").encode("utf-8")).hexdigest()


# The audit row's INSERT is written beside the request. The
# set holds the live writes of the running loop; `drain()` at shutdown lets
# them land before the ClickHouse client goes away.
_TASKS: set[asyncio.Task[Any]] = set()


def _schedule(coro: Any) -> None:
    loop = asyncio.get_running_loop()
    # only live tasks of this loop stay in the set: a task of a closed loop can
    # never complete or be discarded
    for stale in [t for t in _TASKS if t.done() or t.get_loop() is not loop]:
        _TASKS.discard(stale)
    task = loop.create_task(coro)
    register_deferred_task(task)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    task.add_done_callback(_note_failure)


def _note_failure(task: asyncio.Task[Any]) -> None:
    # `audit.emit` never raises; a test double may — retrieve it so the loop
    # does not log "exception was never retrieved"
    if not task.cancelled() and task.exception() is not None:
        log.debug("restricted access audit write failed: %s", task.exception())


async def drain(timeout_s: float = 5.0) -> int:
    """Wait for the audit rows still being written (at most `timeout_s`);
    returns how many were in flight. Shutdown calls it before the client
    disconnects; tests call it to observe the row."""
    live = [t for t in _TASKS if not t.done()]
    if live:
        await asyncio.wait(live, timeout=timeout_s)
    return len(live)


async def note_restricted_access(
    auth: Any,
    *,
    op: str,
    org: str | None,
    namespace: str | None,
    transport: str,
    granted_to: str = "",
) -> bool:
    """One audit row for a request admitted to a restricted namespace (by the
    op gate, or by a raw route's own check). Returns True when the row was
    written (or, with `restricted_audit_inline` off, scheduled). Never raises.

    By default the row is written and waited for before the answer, so a
    process killed after answering never loses it; the read pays that insert's
    round trip, up to `ch_batched_insert_wait_max_ms` of batching, and the part
    write. `restricted_audit_inline=false` writes it beside the request instead
    (same row, same hash, drained at shutdown) and accepts losing it to a
    SIGKILL."""
    if auth is None or not org or not namespace:
        return False
    try:
        from server.identity.app.namespace_classification import is_restricted_cached
        from server.settings import settings

        if not is_restricted_cached(str(org), str(namespace)):
            return False
        from server.memory.domain.trust import actor_for
        from server.observability import audit

        roles = tuple(getattr(auth, "roles", ()))
        counted = tuple(getattr(auth, "wielded_roles", roles))
        write = audit.emit(
            EVENT_TYPE,
            org=str(org),
            namespace=str(namespace),
            actor=actor_for(
                str(getattr(auth, "subject", "") or "-"),
                is_service_account=bool(getattr(auth, "is_service_account", False)),
            ),
            subject={
                "op": op,
                "transport": transport,
                "token_id": str(getattr(auth, "token_id", "") or ""),
                "roles": [r.name.lower() for r in roles],
                # The roles the checks counted, where they differ from the minted ones: a
                # platform_admin the token does not wield counts as writer, so no platform
                # authority admitted the request.
                **(
                    {"wielded_roles": [r.name.lower() for r in counted]} if counted != roles else {}
                ),
                # a mint: the token subject the namespace was granted to
                **({"granted_to": granted_to} if granted_to else {}),
            },
        )
        if settings.restricted_audit_inline:
            await write
        else:
            _schedule(write)
        return True
    except Exception as e:  # noqa: BLE001 — the ledger never fails the request
        log.debug("restricted access audit skipped: %s", e)
        return False


async def reads_named_namespace(org: str, namespace: str, *, op: str, transport: str) -> bool:
    """Whether the current principal reads `namespace` as a viewer: the one gate for a
    namespace a reference names. A refusal that could not be verified marks the request,
    since it decides what the reference answers. A restricted namespace that passes leaves
    one audit row: the transport's gate wrote the row of the scope it admitted, and this
    writes the row of any other."""
    from server.auth import authz
    from server.auth.context import current_auth
    from server.core import request_work

    if not await authz.row_in_scope(org, namespace, authz.Role.VIEWER):
        return False
    if (org, namespace) != request_work.admitted_scope():
        await note_restricted_access(
            current_auth(), op=op, org=org, namespace=namespace, transport=transport
        )
    return True


async def named_namespaces(
    org: str, namespaces: Iterable[str], *, op: str, transport: str
) -> frozenset[str]:
    """The namespaces among `namespaces` that an answer may name to the current
    principal: those it reads as a viewer (`reads_named_namespace`), each distinct one
    asked once. A check that fails or cannot be verified leaves its namespace out and
    marks the request, and a failure logs the error's class, so it withholds a name and
    never fails the answer."""
    from server.auth.fail_closed import note_answered_unverified
    from server.core.errors import LoomServerError

    async def named(namespace: str) -> bool:
        try:
            return await reads_named_namespace(org, namespace, op=op, transport=transport)
        except LoomServerError as e:
            note_answered_unverified()
            log.warning(
                "%s: the caller's reach of a namespace the answer names could not be "
                "checked (%s); the name is withheld",
                op,
                type(e).__name__,
            )
            return False

    asked = sorted({ns for ns in namespaces if ns})
    verdicts = await asyncio.gather(*(named(ns) for ns in asked))
    return frozenset(ns for ns, ok in zip(asked, verdicts, strict=True) if ok)


async def note_restricted_grants(
    auth: Any, *, op: str, org: str, namespaces: list[str], granted_to: str
) -> None:
    """The row of each restricted namespace a token mint granted `granted_to`,
    written concurrently."""
    await asyncio.gather(
        *(
            note_restricted_access(
                auth, op=op, org=org, namespace=ns, transport="http", granted_to=granted_to
            )
            for ns in namespaces
        )
    )


async def note_worker_access(worker: str, *, org: str, namespace: str) -> None:
    """One audit row for a worker's pass over a restricted namespace, written and waited
    for before the pass reads the namespace. No principal stands behind a pass, so the
    row is the worker's own (`worker:<name>`) and names no token. The caller has read
    the classification. Raises when the row is not written: the pass then reads nothing."""
    from server.observability import audit

    await audit.emit_strict(
        EVENT_TYPE,
        org=org,
        namespace=namespace,
        actor=f"worker:{worker}",
        subject={"op": f"worker.{worker}", "transport": "worker", "token_id": "", "roles": []},
    )


__all__ = [
    "EVENT_TYPE",
    "digest_text",
    "drain",
    "named_namespaces",
    "note_restricted_access",
    "note_restricted_grants",
    "note_worker_access",
    "reads_named_namespace",
]
