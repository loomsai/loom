"""Every live namespace has an owner row.

Harnesses mint a namespace per task with a bare first write and walk away, so
without this most namespaces holding live memory would have no owner, no
retention policy and no kind.

The first write a principal makes into an unregistered namespace inserts the registry row
`namespace.register` would have written for it, with that op's defaults: owner = the person
who uses the token (`row_owner`), or none when the name is already in use
(`IdentityDirectory.in_use`), the subject a request acts for is a service account's, the
token acts for nobody and is a service account's, delegated (it writes only where its
creator's grant already puts the name in use) or a minted token pinned to one end user's
rows (`--read-user-id`), or it is of another org (a platform admin's); the description
names the token that wrote;
`kind = 'bench'` when the name is under one of `namespace_bench_prefixes` (else `memory`);
`retention_days = 0`. With a token the row is the only write: no TTL clause is touched (a
per-namespace retention is a clause in eight tables' TTL expressions, and setting one
re-issues `MODIFY TTL` on all of them), no ALTER is issued, and a token is granted nothing. An
owner row is not elevation: the register op's admin grant for its caller would have made a
writer an admin of every namespace it touched (`memory.unlock`
open to writers; `grants.revoke` refusing to remove "the only admin"), and
`resolve_my_namespaces` unions a wildcard token's grants, so a subject's searches fanned
out across every namespace it had ever written to. The owner named on an auto-registered
row may complete its registration with `namespace.register` while nobody else holds a live
grant on it; nothing else changes for the writer.

The row also opts into nothing an absent row did not: every column reader
treats "no row" and the register defaults alike.

Runs from both transports after authorization, before the handler. On a single-user
server a write without a token registers too: its one user wrote it, so the row names
that user (`single_user.single_user_subject`, "you") as owner, or nobody where others
reach the server, and grants that user admin, as `namespace.register` does for a name it
creates. The gate there already admits every call without a token, so the grant elevates
nobody; it lets the user restore into the namespace and change its settings, and adds it
to the user's `all_mine` searches. Such a row is never `bench`, whatever its prefix: the
namespace gc erases an idle bench namespace, which the user's write never asked for.
A new name of another alphabet than the rule's (`naming.fits_rule`) is registered only
where rows are already stored under it; otherwise the write is refused
(`refuse_new_name`), and the refusal is kept for a short while. With auth off and another
identity provider, with `namespace_autoregister_enabled` off and for the planes
`namespace_autoregister_skip_prefixes` names, nothing is registered, so nothing is
refused here either.
Best-effort otherwise: a registry failure never fails the write, and the process
cache is filled only on success so the next write retries; a retry that finds
the earlier write's data records no owner. One point read per (org, namespace) per
process, plus the in-use check when no row exists and `row_owner` names someone (one
ClickHouse statement, and a Postgres read under the Postgres authority); the hot path is a
set lookup.
"""

from __future__ import annotations

import logging
import math
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from server.auth import namespace_rows
from server.core.errors import ValidationError
from server.core.logging_config import log_value
from server.core.naming import NEW_NAME_REFUSED, fits_rule, reserved_for_sso
from server.core.ttl_cache import TtlCache
from server.identity.api.models import NamespaceRegisterInput
from server.identity.app.directory import IdentityDirectory
from server.identity.store.namespace_census import REQUEST_TRACES
from server.operations.base import Operation
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

log = logging.getLogger("loom.namespace_autoregister")

_known: Final[TtlCache[tuple[str, str], bool]] = TtlCache(
    math.inf, name="identity.autoregistered", maxsize=200_000
)

AUTO_REGISTER_TAG = "auto-registered"
# `updated_at`, the table's version column, of an auto-registered row. Aware: the
# driver encodes a naive datetime as host-local time.
AUTO_ROW_VERSION = datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)
# `updated_at` of an ownerless auto row, below `AUTO_ROW_VERSION`: when two first writes
# race, the owned row of the one that found the name free wins.
OWNERLESS_ROW_VERSION = datetime(1970, 1, 1, tzinfo=UTC)
_MISSING = ("", "-", "*")
# The (org, namespace) this request's first write registered with no owner, which the
# write's answer names (`ownerless_advisory`).
_ownerless: ContextVar[tuple[str, str] | None] = ContextVar("ownerless_registration", default=None)
# The census tables a read or a run writes under a name (telemetry, a query, a run's
# ledger row with its request and response), so a writer who searched first still owns
# the name; a name holding only these rows goes to its first writer.
READ_TRACES: Final = REQUEST_TRACES | {"loom.agent_runs"}
# What does not make a name of another alphabet stored (`refuse_new_name`): a request's
# traces and an open erasure name a namespace and hold nothing in it. A live grant does
# count: a name shared before the rule keeps taking writes and grants.
_NOT_STORED: Final = READ_TRACES | {"loom.erasure_requests"}
# Seconds a refused new name stays refused before the next write reads the census again,
# in case a build without the rule has stored rows under it since.
_REFUSED_TTL_S: Final = 30.0  # not a setting: a refusal cache's lifetime, which no operator tunes


class NewNameRefused(ValidationError):
    """VALIDATION_FAILED for a registry row of a new name of another alphabet than the
    rule's (`refuse_new_name`)."""

    def __init__(self) -> None:
        super().__init__(NEW_NAME_REFUSED)


def _csv(value: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in str(value or "").split(",") if p.strip())


def bench_prefixes() -> tuple[str, ...]:
    return _csv(settings.namespace_bench_prefixes)


def classify_kind(namespace: str) -> str:
    """`personal` / `collection` by their reserved prefixes (server/auth/sharing.py),
    `bench` under a bench prefix, else `memory`."""
    from server.auth.sharing import collection_kind

    kind = collection_kind(namespace)
    if kind:
        return kind
    return "bench" if any(namespace.startswith(p) for p in bench_prefixes()) else "memory"


def should_autoregister(op: Operation, org: str | None, namespace: str | None) -> bool:
    """A write-shaped op (WRITER role or above) addressed IN a namespace:
    not an org admin's op (it sets an org-wide control such as an extraction
    policy, whatever namespace it names), not the self-service namespace ops,
    not the code plane, not the operator planes, and not a request whose
    identity is missing or the wildcard."""
    if not settings.namespace_autoregister_enabled:
        return False
    if not org or not namespace or org in _MISSING or namespace in _MISSING:
        return False
    if not op.writes_in_namespace:
        return False
    skip = _csv(settings.namespace_autoregister_skip_prefixes)
    return not any(op.name.startswith(p) for p in skip)


def _remember(org: str, namespace: str) -> None:
    _known.put((org, namespace), True)


def forget_all() -> None:
    """Test seam: drop the process cache."""
    _known.clear()


async def refuse_new_name(org: str, namespace: str, *, ch: Any | None = None) -> None:
    """Refuse a registry row, a grant, a copy's target or a saved default that would start
    `namespace`: raises NewNameRefused when the name is of another alphabet than the
    rule's (`naming.fits_rule`), no registry row holds it, and neither rows nor a live
    grant are stored under it (`_refuse_unstored`). A name that fits reads nothing; a
    registered one is read once per process, a refused one once per `_REFUSED_TTL_S`."""
    if fits_rule(namespace):
        return
    known = _known.get((org, namespace))
    if known is False:
        raise NewNameRefused()
    if known or await _registered(org, namespace, ch or _client()):
        _remember(org, namespace)
        return
    await _refuse_unstored(org, namespace, ch)


async def _refuse_unstored(org: str, namespace: str, ch: Any | None) -> None:
    """Raise NewNameRefused unless rows are stored under (org, namespace) (the census
    less `_NOT_STORED`): a name that already holds rows stays writable."""
    if await IdentityDirectory().in_use(org, namespace, ch=ch, skip=_NOT_STORED):
        return
    _known.put((org, namespace), False, ttl_s=_REFUSED_TTL_S)
    raise NewNameRefused()


def _client() -> Any:
    from server.core.ch import get_client

    return get_client()


async def _registered(org: str, namespace: str, ch: Any) -> bool:
    """Whether a registry row of (org, namespace) exists, one another replica wrote a
    moment ago included."""
    from server.core import pg, pg_registry
    from server.core.ch import sequential_reads

    if pg.enabled():
        return bool(await pg_registry.exists(org, namespace))
    with sequential_reads():
        found = await ch.query_one(
            """
            SELECT 1 AS present
            FROM loom.namespaces
            WHERE org = {org:String} AND namespace = {ns:String}
            LIMIT 1
            """,
            params={"org": org, "ns": namespace},
        )
    return found is not None


def row_owner(org: str, auth: AuthInfo) -> str:
    """The person a first write by `auth` into `org` names as the row's owner, '' for none.

    - A token of another org (a platform admin's): none, as a name in `org` is that org's.
    - A service account's subject (`sa:` in any case: a bot, one of its agents, a token made
      in Settings → Tokens, one minted as `--user-token`, whose `sa` claim is the minter's
      choice), its own or the one a request acts for: none, as an `sa:` subject is never a
      person's (`principals.account_address_refusal`).
    - A request acting for any other subject (`X-Loom-On-Behalf-Of` from a trusted caller,
      an end user's token from its issuer): that subject, for whom the caller writes.
      `person_behind` names nobody here, as it decides whose private reads a token may make.
    - Any other token: `person_behind`, a sign-in's subject or a `--user-token` token's; a
      service account (`loom mint-token` without `--user-token`) and a minted token pinned
      to an end user's rows (`--read-user-id`) name nobody.

    A delegated token's first write names nobody whatever this answers: the gate admits it
    only through its creator's live grant on the name (`authz._check_delegated`), and that
    grant puts the name in use."""
    from server.auth.own_namespace import person_behind

    if auth.org not in ("*", org) or auth.subject.lower().startswith("sa:"):
        return ""
    if auth.impersonated_by:
        return str(auth.subject)
    return person_behind(auth)


async def ensure_registered(
    org: str,
    namespace: str,
    *,
    auth: AuthInfo | None,
    op_name: str,
    ch: Any | None = None,
) -> bool:
    """Insert the registry row for (org, namespace) if none exists. Returns
    True when a row was inserted. The row names the token `auth` as its first writer and
    `row_owner(org, auth)` as its owner; with no token (a single-user server's call), the
    single user as both, or nobody as owner where others reach the server, and the single
    user's admin grant is written first: a row that then fails leaves the grant, which puts
    the name in use, so the next write registers it with no owner, its user still admin. Raises
    NewNameRefused for a new name of another alphabet than the rule's with no rows stored
    under it (`refuse_new_name`); nothing else: a failed read or write registers nothing
    and leaves the write to go on."""

    known = _known.get((org, namespace))
    if known or reserved_for_sso(namespace):
        return False  # an SSO account's row is single sign-on's to create
    if known is False:
        raise NewNameRefused()
    try:
        ch = ch or _client()

        if await _registered(org, namespace, ch):
            _remember(org, namespace)
            return False
        import server.operations  # noqa: F401 — wires handlers before importing one
        from server.identity.app.namespace import (
            insert_admin_grant,
            registry_row,
            resolve_subject,
        )

        if auth is not None:
            owner, writer = row_owner(org, auth), str(auth.subject)
        else:
            from server.auth.single_user import single_user_subject

            owner = single_user_subject()
            writer = owner or "a call without a token"
        # A name that already holds state (data written with auth off, a grant) is not its
        # first writer's to own: the row names no owner, so only an admin completes it.
        # Identity's own directory: the gate's seam takes no `skip`. A name of another
        # alphabet is registered only where rows are stored under it, so it has none.
        if not fits_rule(namespace):
            await _refuse_unstored(org, namespace, ch)
            owner = ""
        elif owner and await IdentityDirectory().in_use(org, namespace, ch=ch, skip=READ_TRACES):
            owner = ""
        if auth is None:
            # Before the row, so a failed grant leaves the name unregistered for the next
            # write to retry both.
            await insert_admin_grant(ch, org, namespace, resolve_subject())
        kind = classify_kind(namespace)
        unbenched = auth is None and kind == "bench"
        if unbenched:
            kind = "memory"
        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        row = registry_row(
            NamespaceRegisterInput(
                org=org,
                namespace=namespace,
                owner_email=owner,
                description=f"Auto-registered on first write ({op_name}) by {writer}.",
                kind="memory" if unbenched else None,  # else by name (`classify_kind`)
                tags=[AUTO_REGISTER_TAG] + (["bench"] if kind == "bench" else []),
                retention_days=0,
            ),
            None,
            now,
        )
        # Both versions sit below any explicit row's (a register, a restriction), so an
        # explicit row wins under FINAL, even one another replica wrote a moment ago.
        row["updated_at"] = AUTO_ROW_VERSION if owner else OWNERLESS_ROW_VERSION
        # Under Postgres it owes its delivery and moves no generation; it never waits for
        # the mirror.
        await namespace_rows.write(org, [row], autoregister=True, ch=ch)
        _remember(org, namespace)
        if not owner and auth is not None:  # the single user holds admin
            _ownerless.set((org, namespace))
        from server.identity.app.traffic_class_registry import note_registered

        note_registered(org, namespace, row)
        log.info(
            "namespace auto-registered: %s/%s kind=%s owner=%s via %s",
            log_value(org),
            log_value(namespace),
            log_value(kind),
            log_value(row["owner_email"] or "-"),
            log_value(op_name),
        )
        return True
    except NewNameRefused:
        raise
    except Exception as e:  # noqa: BLE001 — never fail the write it rides on
        log.warning(
            "namespace auto-register failed for %s/%s: %s",
            log_value(org),
            log_value(namespace),
            log_value(e),
        )
        return False


def ownerless_advisory(org: str, namespace: str) -> str | None:
    """The advisory a write's answer carries when this request registered `namespace` with
    no owner, else None: nobody may then change its settings or decide who joins but an
    admin, which the writer would not otherwise learn."""
    if _ownerless.get() != (org, namespace):
        return None
    return (
        f"ownerless_namespace: this first write registered {namespace!r} with no owner. An"
        " admin of this namespace or of the org can change its settings (namespace.register)"
        " and choose who manages it (grants.create)."
    )


async def maybe_autoregister(
    op: Operation,
    *,
    org: str | None,
    namespace: str | None,
    auth: Any,
) -> bool:
    """The transport hook: after authorization, before the handler. A call without a
    token registers only on a single-user server, whose one user made it."""
    if auth is None:
        if settings.effective_identity_provider() != "single-user":
            return False
    elif not getattr(auth, "subject", ""):
        return False
    if not should_autoregister(op, org, namespace):
        return False
    assert org is not None and namespace is not None
    return await ensure_registered(org, namespace, auth=auth, op_name=op.name)
