"""Server-side idempotency cache backed by `loom.idempotency`.

The lookup reads with sequential consistency, so a retry landing on another
replica sees an answer stored a moment ago. A miss takes the key's deployment-wide
in-progress claim (`server.core.leases`) until the request has answered, by which
time the answer is stored: a duplicate arriving meanwhile, on any replica, is
answered IDEMPOTENT_IN_PROGRESS (retry after a moment) instead of running the
handler twice. A keyed call fails closed: a stored answer that cannot be read, or a
claim store that cannot answer, refuses it with 503 BACKEND_UNAVAILABLE, since running
it could apply its write a second time. Read-only ops and ops declared `replays=False`
bypass the cache. Storing the answer stays best-effort: the write has applied by then,
so a failed store lets one resend run again, except for the ops that record their key
with their write. Under Postgres the ops in `COMMITTED_REPLAY_OPS` commit it with their
revisions (the update ops once every replica reads such a commit,
`server.memory.app.update._commits_key`); under ClickHouse only the ops in
`ROW_REPLAY_OPS` record it on the revision they write (`client_op_id`).

A stored answer belongs to whoever caused it: the row key
is `scoped_key` over the caller's org, subject, the end user its token is
pinned to, the operation and the client's key, the row carries the org the call
acted in and that subject for erasure, and both transports consult the cache only
after the token, authorization and policy gates have admitted the call. A replay
therefore never reaches an anonymous caller, another tenant, another end user of
the same subject or another operation.

The row of a call to an op addressed by a row's id also records, in `row_namespace`,
the namespace its handler's check admitted the caller on as the one that holds that
row, or "-" where it admitted the caller on none: the transports serve that answer to a
repeat whose caller holds the op's role on the recorded namespace
(`gates.idempotency_check`). Every other row records "".

Every row also records, in `handler_checks`, each namespace the call's handler was
admitted on beside the ones a repeat is checked on anyway, with the name of the highest
role it was admitted at: the transports serve the answer to a repeat whose caller holds
each of those roles. A row that records none is served on the checks above alone.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cache, partial
from typing import Any

from server.core import election_fence, governance_journal, leases, pg, request_work
from server.core.background import TaskSet
from server.core.ch import decision_reads, get_client, own_write_reads
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError, NotFoundError
from server.settings import settings

log = logging.getLogger(__name__)

TTL = timedelta(hours=24)
# The mark of an input field that carries a credential (`server.operations.base.CREDENTIAL`),
# and the label of the key a body holding one is hashed under (`request_hash`).
_CREDENTIAL_MARK = "x-loom-credential"
_CREDENTIAL_LABEL = b"loom-idempotency-credential-body"
# The message of IDEMPOTENT_CONFLICT, whichever transport or step answers it: the key was
# sent before with another body or other tool arguments.
CONFLICT_MESSAGE = "Idempotency key reused with different arguments"


@dataclass(frozen=True)
class CacheHit:
    status_code: int
    body: dict[str, Any] | list[Any] | str | int | float | bool | None
    headers: dict[str, str]
    # The namespace the row records (`store`), or that holds the row a committed
    # memory.update_by_id revised (`_committed_hit`): "" where it records none.
    row_namespace: str = ""
    # The checks the row records (`store`): namespace to role name; empty for none.
    handler_checks: dict[str, str] = field(default_factory=dict)
    # Rebuilt from what an earlier send committed (`_committed_hit`), not a stored answer.
    committed: bool = False


@dataclass(frozen=True)
class CacheResult:
    """Result of `check()`. At most one of `hit` / `conflict` is set;
    a fresh miss is `(hit=None, conflict=False)`. `in_progress` (with
    `conflict`): a request with this key is still running."""

    hit: CacheHit | None
    conflict: bool
    in_progress: bool = False


# The in-progress claim is renewed while the handler runs; a holder that dies
# frees the key after this.
IN_PROGRESS_TTL_S = 60
_releases = TaskSet()
# Under the Postgres authority: the (org, key, lease token) this request claimed and
# its operation; a memory commit of the operation marks the key committed in the same
# transaction.
_bound: ContextVar[tuple[str, str, int] | None] = ContextVar("loom_idempotency_key", default=None)
_bound_op: ContextVar[str] = ContextVar("loom_idempotency_op", default="")
# Under the ClickHouse authority, the operations whose revision carries the request's key
# (`client_op_id`): a resend whose stored answer is missing is answered from that revision.
ROW_REPLAY_OPS = frozenset({"memory.update", "memory.update_by_id"})
# The operations whose answer `_committed_hit` rebuilds from their revisions. Another
# operation's commit (`profile.set` writes through memory.set) leaves its key running.
COMMITTED_REPLAY_OPS = frozenset(
    {"memory.set", "memory.bulk_set", "memory.append_batch", *ROW_REPLAY_OPS}
)
# Under the ClickHouse authority: the (scoped key, body hash) this request's revision
# records and looks up, None when its operation is not one of ROW_REPLAY_OPS or it sent no
# key.
_row_key: ContextVar[tuple[str, str] | None] = ContextVar("loom_idempotency_row_key", default=None)
# Replay outcomes since the process started, by (operation, result): `replayed` (a stored
# answer served), `committed` (an answer rebuilt from what the request committed),
# `conflict`, `in_progress`, `refused` (the store did not answer) and `store_failed` (an
# answer not kept). `loom.idempotent.replays_total` reads them.
_OUTCOMES: Counter[tuple[str, str]] = Counter()
# The outcomes a request's ledger row names (`out_idempotent_replay`).
_ANSWERED = frozenset({"replayed", "committed", "refused"})


def bound_key() -> tuple[str, str, int] | None:
    """The claim a commit marks committed, when the request's operation replays one."""
    return _bound.get() if _bound_op.get() in COMMITTED_REPLAY_OPS else None


def bind_row_key(operation: str, key: str, body_hash: str) -> None:
    """Under the ClickHouse authority, after a miss: the key and body hash the request's
    revision records, when its operation replays from its row."""
    _row_key.set((key, body_hash) if operation in ROW_REPLAY_OPS else None)


def row_key() -> tuple[str, str] | None:
    """The (scoped key, body hash) this request's revision records and looks up; None for
    none."""
    return _row_key.get()


def client_op_id() -> str:
    """The `client_op_id` column of this request's revision, "<scoped key>.<body hash>";
    "" for none."""
    bound = _row_key.get()
    return f"{bound[0]}.{bound[1]}" if bound is not None else ""


def unbind() -> None:
    """Forget the claim of the previous call in this context (an MCP batch runs its
    calls in one), so a call without a key commits under none."""
    _bound.set(None)
    _bound_op.set("")
    _row_key.set(None)


def note(operation: str, result: str) -> None:
    """Count one replay outcome of `operation`; one that answers the request is named on
    its ledger row too."""
    _OUTCOMES[operation, result] += 1
    if result in _ANSWERED:
        request_work.note_idempotent_replay(result)


def outcomes() -> dict[tuple[str, str], int]:
    """The replay outcomes counted since the process started (`note`)."""
    return dict(_OUTCOMES)


def unanswered() -> BackendUnavailableError:
    """The refusal of a keyed call whose stored answer or claim could not be read: nothing
    ran, so the same call may be sent again."""
    return BackendUnavailableError(
        "the idempotency store did not answer; resend the same call with the same key",
        retry_after_s=1,
        reason="idempotency_unavailable",  # a client resends it with its key on any op
        retryable=True,
    )


def hash_body(body: Any) -> str:
    """Deterministic content hash. Sorted keys; tolerates `None` body."""
    return hashlib.sha256(_encoded(body)).hexdigest()


def _encoded(body: Any) -> bytes:
    return json.dumps(body if body is not None else {}, sort_keys=True, default=str).encode()


def request_hash(payload: Any, *, unset: tuple[str, ...] = ()) -> str:
    """The hash an idempotency row keys a request's body on: the op's
    validated input, every field as the handler receives it. Both transports
    hash it, so a key sent over HTTP replays over MCP and back. `unset` names
    fields a transport filled on the caller's behalf (MCP's session run) that
    reset to the model default first — they say which connection carried
    the call, not what was asked. A body with a credential field is hashed under a key
    only the deployment holds (`LOOM_JWT_SECRET`), so whoever reads the stored hash has
    nothing to test a guessed password or token against."""
    body = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else payload
    model = payload.__class__
    if unset and isinstance(body, dict):
        fields = model.model_fields
        for name in unset:
            if name in fields:
                body[name] = fields[name].get_default(call_default_factory=True)
    if not _carries_credential(model):
        return hash_body(body)
    key = hmac.new(settings.jwt_secret.encode(), _CREDENTIAL_LABEL, hashlib.sha256).digest()
    return hmac.new(key, _encoded(body), hashlib.sha256).hexdigest()


@cache  # by the model class: its fields are fixed once it is defined
def _carries_credential(model: type) -> bool:
    """Whether input model `model` has a field marked as carrying a credential
    (`server.operations.base.CREDENTIAL`)."""
    fields = getattr(model, "model_fields", None) or {}
    return any(
        isinstance(extra := info.json_schema_extra, dict) and extra.get(_CREDENTIAL_MARK) is True
        for info in fields.values()
    )


def scoped_key(
    client_key: str, *, org: str, subject: str, operation: str, pinned_user: str = ""
) -> str:
    """The stored row key for `client_key` sent by (org, subject) to
    `operation`, hashed so the ORDER BY column keeps one fixed width.
    `pinned_user` is the end user the caller's token is pinned to: a part of
    its own, hashed only when there is one, so a pinned token's key is no other
    pin's and no unpinned token's, whatever client key either sends.

    The parts are hashed as a JSON array, never joined on a separator: a
    separator a caller can put in its own key or subject would let two
    different tuples encode to the same bytes. "v3" marks rows keyed this way."""
    parts = ["v3", org, subject, operation, client_key]
    if pinned_user:
        parts.append(pinned_user)
    encoded = json.dumps(parts, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Scope:
    """One request's replay row: its key, and the org and subject the row is stamped
    with. The key is a hash of the caller's org, subject and pinned end user,
    the op and the client's key. `org` is the org the row is filed under, the one
    the call acted in, and `subject` the caller's: erasure finds an org's or a
    principal's cached answers by them."""

    key: str
    org: str
    subject: str


def scope(
    client_key: str,
    *,
    org: str,
    subject: str,
    operation: str,
    pinned_user: str,
    filed_under: str,
) -> Scope:
    """The replay row of a request by (org, subject, `pinned_user`) to `operation`.
    `pinned_user` is "" for a caller with no pin and has no default, so a call site
    that leaves it out fails the type check. `filed_under` is the org the call acted
    in, which the row carries; the key is hashed over `org`, the caller's own."""
    key = scoped_key(
        client_key, org=org, subject=subject, operation=operation, pinned_user=pinned_user
    )
    return Scope(key=key, org=filed_under, subject=subject)


def _to_str(v: Any) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8")
    return str(v)


async def check(idempotency_key: str, body_hash: str) -> CacheResult:
    """Lookup the cache. Returns (hit, conflict) tuple semantics.

    Inside a request, the key's in-progress claim is taken while the stored answer
    is read, and held until the request has answered. Held elsewhere: the other
    request may have stored its answer since, so the row is read once more before
    answering IDEMPOTENT_IN_PROGRESS. A stored answer that cannot be read, or on a miss a
    claim the lease store cannot take, raises `unanswered()`: a stored answer or a
    conflict is answered without the claim."""
    claiming = asyncio.ensure_future(_claim(idempotency_key))
    try:
        with own_write_reads():  # an answer another replica stored a moment ago
            row = await _stored(idempotency_key)
    except asyncio.CancelledError:
        _drop(claiming)
        raise
    except Exception as e:  # noqa: BLE001 — an unread answer refuses the call: it may have run
        _drop(claiming)
        log.warning("idempotency.check: the stored answer was not read: %s", error_summary(e))
        raise unanswered() from None
    found = _result(row, body_hash) if row is not None else None
    try:
        free, claim = await claiming
    except BackendUnavailableError:
        if found is None:
            raise
        return found  # a stored answer or a conflict takes no claim
    if found is not None:
        if claim is not None:
            # A hit holds no claim: a replay runs no handler, and a hit that is not served
            # runs as a call with no key.
            await _release_beside_answer(claim)
        return found
    if claim is not None:
        from server.core import request_tail

        request_tail.defer(partial(_release_beside_answer, claim))
    if free:
        return CacheResult(hit=None, conflict=False)
    try:
        with own_write_reads():
            row = await _stored(idempotency_key)
    except Exception:  # noqa: BLE001 — the other request still runs: refused below
        row = None
    found = _result(row, body_hash) if row is not None else None
    return found or CacheResult(hit=None, conflict=True, in_progress=True)


async def _stored(idempotency_key: str) -> dict[str, Any] | None:
    """The stored answer of the key. A decision statement: a short read runs the write
    a second time."""
    with decision_reads():
        return await get_client().query_one(
            "SELECT body_hash, status_code, response_body, response_headers, expires_at, "
            "row_namespace, handler_checks "
            "FROM loom.idempotency FINAL WHERE idempotency_key = {k:String}",
            params={"k": idempotency_key},
        )


async def _claim(idempotency_key: str) -> tuple[bool, leases.Lease | None]:
    """(free, claim): whether no other request holds the key, and the claim taken
    for this one. Only inside a request; a claim store that cannot answer raises
    `unanswered()`: a claim nobody could take would let two resends both run."""
    from server.core import request_tail

    if not request_tail.active():
        return True, None
    try:
        # The client's key is a fresh UUID: inserted without reading it first.
        claim = await leases.take(
            f"idem:{idempotency_key}", ttl_s=IN_PROGRESS_TTL_S, renew=True, expect_free=True
        )
    except leases.LeaseUnavailable:
        log.warning("idempotency: the in-progress claim could not be taken")
        raise unanswered() from None
    return claim is not None, claim


def _drop(claiming: asyncio.Future[tuple[bool, leases.Lease | None]]) -> None:
    """A check that ends during its read gives its claim up (a cancelled take releases
    what it may have written)."""
    if not claiming.done():
        claiming.cancel()
    elif (
        not claiming.cancelled()
        and claiming.exception() is None
        and (claim := claiming.result()[1]) is not None
    ):
        _releases.spawn(claim.release(), name="loom-idempotency-release")


async def _release_beside_answer(claim: leases.Lease) -> None:
    """The answer is stored when the tail runs, and a duplicate reads it before the
    claim: the release need not hold the answer back."""
    _releases.spawn(claim.release(), name="loom-idempotency-release")


def _result(row: dict[str, Any], body_hash: str) -> CacheResult | None:
    """The stored row's verdict; None when it has expired (a miss)."""
    # CH returns naive datetimes; we normalize to naive on write.
    now_naive = naive_utc_now()
    expires_at = row["expires_at"]
    if isinstance(expires_at, datetime) and expires_at < now_naive:
        return None

    stored_body_hash = _to_str(row["body_hash"])
    if stored_body_hash != body_hash:
        return CacheResult(hit=None, conflict=True)

    return CacheResult(
        hit=CacheHit(
            status_code=int(row["status_code"]),
            body=json.loads(row["response_body"]) if row["response_body"] else None,
            headers=json.loads(row["response_headers"] or "{}"),
            row_namespace=_to_str(row["row_namespace"]),
            handler_checks={_to_str(k): _to_str(v) for k, v in row["handler_checks"].items()},
        ),
        conflict=False,
    )


async def store(
    idempotency_key: str,
    body_hash: str,
    operation: str,
    status_code: int,
    response_body: Any,
    response_headers: dict[str, str] | None = None,
    *,
    org: str,
    subject: str,
    row_namespace: str,
    handler_checks: dict[str, str],
) -> None:
    """Best-effort cache write after a successful handler. Never raises: the write has
    applied, so a refusal now would invite another attempt. A failed insert means the next
    retry runs the handler again (`store_failed`), unless its op committed its key with
    the write.
    `org` is the org the call acted in and `subject` the admitted caller's (the
    `Scope` the key was made from), so erasure can delete the row. `row_namespace`:
    for an op addressed by a row's id, the namespace its handler's check admitted the
    caller on as the one that holds the row, or "-" for none; "" records nothing.
    `handler_checks`: each other namespace the call's handler was admitted on, with the
    name of the highest role it was admitted at; {} records none."""
    if pg.enabled():
        await _pg_store(
            org,
            idempotency_key,
            operation,
            status_code,
            response_body,
            response_headers,
            row_namespace,
            handler_checks,
        )
        return
    now = naive_utc_now()
    try:
        await get_client().insert(
            "loom.idempotency",
            [
                {
                    "idempotency_key": idempotency_key,
                    "org": org,
                    "subject": subject,
                    "body_hash": body_hash,
                    "operation": operation,
                    "status_code": status_code,
                    "response_body": json.dumps(response_body, sort_keys=True, default=str),
                    "response_headers": json.dumps(response_headers or {}, sort_keys=True),
                    "row_namespace": row_namespace,
                    "handler_checks": handler_checks,
                    "created_at": now,
                    "expires_at": now + TTL,
                }
            ],
        )
    except Exception:  # the write has applied: a failed store lets a retry run it again
        log.exception("idempotency.store failed for key=%s op=%s", idempotency_key, operation)
        note(operation, "store_failed")


# ---- the Postgres authority ----------------------------------------------------

_PG_READ = """
SELECT request_digest, state, operation, lease_token,
       coalesce(lease_until > now(), false) AS held, expires_at < now() AS expired,
       status_code, response_body, response_headers, revisions, row_namespace,
       handler_checks
FROM loom.idempotency WHERE org = $1 AND key_hash = $2 FOR UPDATE
"""


async def check_owned(owner: Scope, operation: str, body_hash: str) -> CacheResult:
    """`check` under the Postgres authority: the key lives in `loom.idempotency` beside
    the revisions it commits. The key's row is read and claimed in one transaction; a
    Postgres that cannot answer refuses the call as `check`'s store does (`unanswered()`).

    No row (or an expired one): this request claims it (`running`, a lease, token
    1) and runs. `done`: the stored answer. `committed`: the revisions a request
    committed before its answer was lost, replayed as such (`_committed_hit`).
    `running` or `committed` under a live lease: IDEMPOTENT_IN_PROGRESS. `running`
    past its lease: taken over under the next token, so the request it replaces
    can no longer commit under the key. Another body under the key: a conflict."""
    from server.core import request_tail

    in_request = request_tail.active()
    try:
        async with pg.transaction() as conn:
            # A claim made now is either fenced by an erasure's step or stamped after it; the
            # step's fence is brief, so a request that meets it is told to retry.
            if in_request and not await pg.try_claim_lock(conn, owner.org):
                return CacheResult(hit=None, conflict=True, in_progress=True)
            row = await conn.fetchrow(_PG_READ, owner.org, owner.key)
            if row is not None and row["expired"]:
                with governance_journal.not_journalled("store.settled"):
                    await conn.execute(
                        "DELETE FROM loom.idempotency WHERE org = $1 AND key_hash = $2",
                        owner.org,
                        owner.key,
                    )
                row = None
            if row is not None and row["request_digest"] != body_hash:
                return CacheResult(hit=None, conflict=True)
            if row is not None and row["state"] == "done":
                return CacheResult(hit=_done_hit(row), conflict=False)
            if row is not None and row["held"]:
                return CacheResult(hit=None, conflict=True, in_progress=True)
            if row is not None and row["state"] == "committed":
                return CacheResult(hit=await _committed_hit(conn, row), conflict=False)
            if not in_request:
                return CacheResult(hit=None, conflict=False)
            if row is None:
                token = await conn.fetchval(
                    "INSERT INTO loom.idempotency (org, key_hash, subject, operation, "
                    "request_digest, state, lease_until, expires_at, created_at) "
                    "VALUES ($1, $2, $3, $4, $5, 'running', now() + make_interval(secs => $6), "
                    "now() + make_interval(secs => $7), clock_timestamp()) "
                    "ON CONFLICT (org, key_hash) DO NOTHING RETURNING lease_token",
                    owner.org,
                    owner.key,
                    owner.subject,
                    operation,
                    body_hash,
                    float(IN_PROGRESS_TTL_S),
                    TTL.total_seconds(),
                )
                if token is None:  # claimed by a request that read no row either
                    return CacheResult(hit=None, conflict=True, in_progress=True)
            else:
                token = await conn.fetchval(
                    # The claim is this request's from now: an erasure's census reads
                    # `created_at` (`steps_pg.pg_residue`).
                    "UPDATE loom.idempotency SET lease_token = lease_token + 1, "
                    "lease_until = now() + make_interval(secs => $3), "
                    "created_at = clock_timestamp(), "
                    "expires_at = now() + make_interval(secs => $4) "
                    "WHERE org = $1 AND key_hash = $2 RETURNING lease_token",
                    owner.org,
                    owner.key,
                    float(IN_PROGRESS_TTL_S),
                    TTL.total_seconds(),
                )
    except pg.PostgresUnavailableError as e:
        log.warning("idempotency.check_owned: the key's row was not read: %s", error_summary(e))
        raise unanswered() from None
    _bound.set((owner.org, owner.key, int(token)))
    _bound_op.set(operation)
    renewing = _releases.spawn(
        _pg_renew(owner.org, owner.key, int(token)), name="loom-idempotency-renew"
    )
    request_tail.defer(partial(_pg_release, owner.org, owner.key, int(token), renewing))
    return CacheResult(hit=None, conflict=False)


async def _pg_renew(org: str, key: str, token: int) -> None:
    """Keep this request's claim while it runs, so its retry does not take it over: its
    lease is extended every third of it, under the request's token, until the answer
    is stored or the claim released."""
    while True:
        await asyncio.sleep(IN_PROGRESS_TTL_S / 3)
        try:
            held = await pg.execute(
                "UPDATE loom.idempotency SET lease_until = now() + make_interval(secs => $4) "
                "WHERE org = $1 AND key_hash = $2 AND lease_token = $3 AND state <> 'done'",
                org,
                key,
                token,
                float(IN_PROGRESS_TTL_S),
            )
        except Exception:  # noqa: BLE001 — the lease runs out instead
            log.warning("idempotency: claim renewal failed for key=%s", key)
            continue
        if held == "UPDATE 0":
            return


def _done_hit(row: Any) -> CacheHit:
    return CacheHit(
        status_code=int(row["status_code"] or 200),
        body=row["response_body"],
        headers=dict(row["response_headers"] or {}),
        row_namespace=row["row_namespace"] or "",  # null: the row records none
        handler_checks=dict(row["handler_checks"] or {}),  # null: the row records none
    )


async def _committed_hit(conn: Any, row: Any) -> CacheHit:
    """What a request committed before its answer was lost, in its op's answer shape
    (only those of COMMITTED_REPLAY_OPS mark their keys committed): each revision's
    identity, the first one's at the top level for memory.set, one `written` result
    per row for memory.bulk_set and memory.append_batch, the revision's `new_version`
    and hash for memory.update and memory.update_by_id, marked
    `idempotent_replay: committed`. memory.update_by_id is addressed by the row's id, so
    its answer records the namespace that holds the row, as its stored answer does
    (`gates._stored_answer_admitted`). Their ClickHouse rows are the publication lanes'
    to send, as for any commit. The memory journal keeps each revision for as long as
    its answer is kept (`pg_journal_partitions`)."""
    refs = list(row["revisions"] or [])
    revs = await conn.fetch(
        "SELECT DISTINCT ON (j.seq, j.org, j.namespace) j.namespace, j.seq, "
        "j.memory_id::text AS memory_id, "
        "j.version, j.content_sha256, j.memory_key FROM loom.memory_journal j "
        "JOIN unnest($1::text[], $2::text[], $3::bigint[]) AS k(org, namespace, seq) "
        "USING (org, namespace, seq) ORDER BY j.seq, j.org, j.namespace, j.committed_at DESC",
        [str(r[0]) for r in refs],
        [str(r[1]) for r in refs],
        [int(r[2]) for r in refs],
    )
    if len(revs) < len(refs):
        # An erasure removed some of what it committed (a batch across users or
        # namespaces may keep the rest): no answer names what is gone, so none is given.
        raise NotFoundError("the memory this request committed was erased")
    revisions = [
        {
            "namespace": r["namespace"],
            "memory_key": r["memory_key"],
            "memory_id": r["memory_id"],
            "version": int(r["version"]),
            "content_sha256": r["content_sha256"],
        }
        for r in revs
    ]
    operation = row["operation"]
    row_namespace = ""
    body: dict[str, Any]
    if operation in {"memory.bulk_set", "memory.append_batch"}:
        body = {
            "written": [
                {k: r[k] for k in ("memory_key", "version", "memory_id")} for r in revisions
            ]
        }
    elif operation in {"memory.update", "memory.update_by_id"}:
        first = revisions[0]
        body = {
            "updated": True,
            "new_version": first["version"],
            "content_sha256": first["content_sha256"],
        }
        if operation == "memory.update":
            body |= {"memory_id": first["memory_id"], "memory_key": first["memory_key"]}
        else:
            row_namespace = first["namespace"]
    else:  # memory.set's: the row at the top level
        body = {**(revisions[0] if revisions else {}), "revisions": revisions}
    body["idempotent_replay"] = "committed"
    return CacheHit(
        status_code=200,
        body=body,
        headers={"X-Loom-Idempotent-Replay": "committed"},
        row_namespace=row_namespace,
        committed=True,
    )


async def _pg_store(
    org: str,
    key: str,
    operation: str,
    status_code: int,
    response_body: Any,
    response_headers: dict[str, str] | None,
    row_namespace: str,
    handler_checks: dict[str, str],
) -> None:
    bound = _bound.get()
    if bound is None or bound[:2] != (org, key):
        return
    try:
        # In a transaction: its commit waits for the standby, so a failover keeps the
        # answer and a retry replays it instead of running the op again.
        async with pg.transaction() as conn:
            await conn.execute(
                "UPDATE loom.idempotency SET state = 'done', status_code = $4, "
                "response_body = $5, response_headers = $6, row_namespace = $7, "
                "handler_checks = $8, lease_until = NULL "
                "WHERE org = $1 AND key_hash = $2 AND lease_token = $3",
                org,
                key,
                bound[2],
                status_code,
                # Through JSON once: a datetime or a model in the body becomes its text.
                json.loads(json.dumps(response_body, default=str)),
                response_headers or {},
                row_namespace or None,
                handler_checks or None,
            )
    except Exception as e:  # noqa: BLE001 — the answer stands; a retry gets the committed replay
        # Its type and code only: the error may quote the answer.
        log.warning("idempotency.store failed for key=%s: %s", key, error_summary(e))
        note(operation, "store_failed")


async def sweep_expired(limit: int, after: datetime | None = None) -> tuple[int, datetime | None]:
    """Delete up to `limit` idempotency keys past their retention, oldest first from
    `after` (the retention worker's cursor; None: the head of the index): a retry with
    one of them runs as a new request. Returns how many, and the latest expiry deleted.
    Leader-only: fenced by the workers election's term."""
    row = await pg.fetchrow(
        "WITH gone AS (DELETE FROM loom.idempotency WHERE ctid IN ("
        "  SELECT ctid FROM loom.idempotency WHERE expires_at < now() "
        "  AND expires_at >= coalesce($2::timestamptz, '-infinity') "
        f"  AND {election_fence.fence(3, 4)} "
        "  ORDER BY expires_at LIMIT $1 FOR UPDATE SKIP LOCKED) RETURNING expires_at) "
        "SELECT count(*), max(expires_at) FROM gone",
        limit,
        after,
        *election_fence.fence_args(),
    )
    return int(row[0]), row[1]


async def expired_age(after: datetime | None = None) -> float:
    """Seconds since the first key `sweep_expired` would delete from `after` expired; 0
    for none."""
    age = await pg.fetchval(
        "SELECT extract(epoch FROM now() - expires_at) FROM loom.idempotency "
        "WHERE expires_at < now() AND expires_at >= coalesce($1::timestamptz, '-infinity') "
        "ORDER BY expires_at LIMIT 1",
        after,
    )
    return float(age or 0)


async def _pg_release(org: str, key: str, token: int, renewing: Any = None) -> None:
    """A request that answered without a stored answer gives its claim up, so the next
    retry does not wait out the lease: one that never committed deletes it (the retry
    runs), one that committed (an error after its commit) ends its lease (the retry
    gets the committed replay)."""
    if renewing is not None:
        renewing.cancel()
    try:
        with governance_journal.not_journalled("store.settled"):
            await pg.execute(
                "WITH gone AS (DELETE FROM loom.idempotency "
                "  WHERE org = $1 AND key_hash = $2 AND lease_token = $3 AND state = 'running') "
                "UPDATE loom.idempotency SET lease_until = now() "
                "WHERE org = $1 AND key_hash = $2 AND lease_token = $3 AND state = 'committed'",
                org,
                key,
                token,
            )
    except Exception:  # noqa: BLE001 — the lease runs out instead
        log.warning("idempotency: claim release failed for key=%s", key)
