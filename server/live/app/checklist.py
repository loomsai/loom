"""The checks a ClickHouse registration passes before anything is stored, and again on a
schedule.

An add or a rotate runs them on the candidate it would store, and a re-check on the stored
registration, before it takes the namespace's claim, so a slow target never holds the
claim. Items 1 to 3 run first and stop at the first failure, since each later item needs a
connection: the host and each replica host vetted through `registrations.vet` (1), TLS
unless every address is loopback (2), and a login that reads the server's version (3). A
failed login is told apart by the driver's exception type and ClickHouse's code only, in
fixed words: the driver's text can name the login and the address.

Items 4 to 10 then judge the user's read-only posture and its objects on the login's
connection, each from what the server answers: read-only mode it cannot leave (4), no DDL
(5), limits pinned with overflow mode `throw` (6), read access only and no view of other
users' statements (7), a quota (8), the settings Loom sends being ones it may change (9),
and every allowed object readable (10), whose columns become the stored description. When
LOOM_CH_PROFILE_LIVE names the operator's live settings profile, item 11 checks the user
has it enabled on the same connection. Every item runs, so a refusal names each failing
one; a statement that fails for any reason but the refusal its item expects fails the item
with its fixed sentence, and only the statement and its code are logged. The connection
sends no `readonly`, and no check depends on the client library's own setting checks,
which another module of the process may change.

The golden check (item 12, `check_spec`) runs when an admin approves a spec, on the stored
registration, after item 1 again on every host: each operation's statement, bound to its
golden parameters, must answer the operation's declared columns, names and types exactly,
in a read of no rows.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, Final

from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import remote_ch
from server.core.background import bounded_gather
from server.core.ch_errors import UNKNOWN_DATABASE_CODE, UNKNOWN_TABLE_CODE, error_code
from server.core.datetimes import utc_now
from server.core.errors import ValidationError
from server.core.secrets_at_rest import unseal
from server.live.app import registrations
from server.live.domain import checks, digests
from server.live.domain.checks import CheckResult
from server.live.domain.model import Limits, Operation, SourceRow, Spec
from server.live.domain.outcomes import upstream_class
from server.live.domain.spec import Bound, bind, statement_of
from server.live.store import remote_clickhouse
from server.live.store.remote_clickhouse import (
    COLUMNS_READ_MAX,
    COLUMNS_SQL,
    CREDENTIAL_PURPOSE,
    ENABLED_ROLES_SQL,
    GRANTS_SQL,
    MODE_SQL,
    OBJECT_SQL,
    PROCESSES_PLAN_SQL,
    PROFILE_SQL,
    QUOTA_SQL,
    SETTINGS_SQL,
    TABLES_SQL,
)
from server.settings import settings
from server.tracker.app.onboarding import review_grants

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Candidate:
    """What an add or a rotate would store, without the secret."""

    # The org whose registration it is: item 1 vets its hosts for it.
    org: str
    engine: str
    credential_mode: str
    engine_json: str
    host: str
    port: int
    secure: bool
    database: str
    login: str
    replica_hosts: tuple[str, ...]
    objects: tuple[str, ...]
    cluster_reads: bool
    limits: Limits
    # Objects no row policy restricts, by the admin's word: their row counts are stored.
    attested_objects: tuple[str, ...] = ()

    def connection(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "secure": self.secure,
            "database": self.database,
            "login": self.login,
        }


def target(c: Candidate | SourceRow) -> tuple[Any, ...]:
    """Where, and as whom, a stored secret goes: a credential-less re-add may not change
    it."""
    return (c.engine, c.host, c.port, c.secure, c.login, tuple(sorted(c.replica_hosts)))


def candidate_of(row: SourceRow) -> Candidate:
    """The candidate a stored registration holds, for a rotate."""
    return Candidate(
        org=row.org,
        engine=row.engine,
        credential_mode=row.credential_mode,
        engine_json=row.engine_json,
        host=row.host,
        port=row.port,
        secure=row.secure,
        database=row.database,
        login=row.login,
        replica_hosts=row.replica_hosts,
        objects=row.objects,
        cluster_reads=row.cluster_reads,
        limits=row.limits,
        attested_objects=row.attested_objects,
    )


def _login_refusal(e: BaseException) -> str:
    match remote_ch.failure(e):
        case "auth":
            return checks.LOGIN_REFUSED
        case "unreachable":
            return checks.LOGIN_UNREACHABLE
    return checks.LOGIN_FAILED


async def _vetted(org: str, hosts: Sequence[str]) -> tuple[str, list[str]]:
    """Item 1 on `hosts`: (the first refusal in host order, "" when none; each host's
    vetted address). The hosts are vetted at once, so a slow resolver costs the slowest
    lookup."""
    vetted = await asyncio.gather(*(registrations.vet(org, h) for h in hosts))
    return next((r for r, _ in vetted if r), ""), [address for _, address in vetted]


async def _reach(c: Candidate) -> tuple[list[CheckResult], str]:
    """Items 1 and 2: (results, the vetted address the login goes to, "" when one failed)."""
    refusal, addresses = await _vetted(c.org, (c.host, *c.replica_hosts))
    if refusal:
        return [checks.result("host", False, detail=refusal)], ""
    results = [checks.result("host", True)]
    if not (c.secure or all(ipaddress.ip_address(a).is_loopback for a in addresses)):
        return [*results, checks.result("tls", False)], ""
    return [*results, checks.result("tls", True)], addresses[0]


async def run_full(
    c: Candidate, password: str, *, principal: str
) -> tuple[list[CheckResult], str, str]:
    """The ClickHouse checklist before the golden check, items 1 to 11: (results, the
    server's version, the objects' description as JSON). Items 3 to 11 share one
    connection: a target lost after the login fails the items it no longer answers, each
    in its fixed words. `principal`: the principal set the run is for, whose tag the
    target counts its statements under."""
    results, address = await _reach(c)
    if not address:
        return results, "", "[]"
    async with AsyncExitStack() as stack:
        try:
            client = await stack.enter_async_context(
                remote_clickhouse.connection(c.connection(), password=password, address=address)
            )
            answer = await remote_clickhouse.query(client, "SELECT version() AS v")
        except (DatabaseError, TimeoutError) as e:
            log.info("live source login failed: %s", type(e).__name__)
            return [*results, checks.result("login", False, detail=_login_refusal(e))], "", "[]"
        except Exception as e:  # noqa: BLE001 — the driver's text can hold the login; its type is logged
            log.warning("live source login failed: %s", type(e).__name__)
            raise ValidationError(checks.LOGIN_FAILED) from None
        version = str(answer[0].get("v", "")) if answer else ""
        read_only, objects_json = await run_read_only_checks(
            client, c, version, principal=principal
        )
    return [*results, checks.result("login", True), *read_only], version, objects_json


# What item 10 says of an object that cannot be read, by the code its read failed with.
_UNREADABLE: Mapping[int, str] = {
    UNKNOWN_TABLE_CODE: "not found",
    UNKNOWN_DATABASE_CODE: "not found",
    checks.ACCESS_DENIED: "access denied",
    164: "a view the user cannot read in read-only mode",
}


async def _ask(
    client: Any,
    sql: str,
    params: Mapping[str, Any] | None = None,
    *,
    settings: Mapping[str, Any] | None = None,
    expected: AbstractSet[int] = frozenset(),
) -> tuple[list[dict[str, Any]] | None, int | None]:
    """One check statement: (its rows, None), or (None, the code it failed with: 0 when
    the failure carries none, a timeout or a lost connection). A code outside `expected`,
    the answers its item reads as a verdict, is logged with the statement, never the
    driver's text."""
    try:
        return await remote_clickhouse.query(client, sql, params, settings=settings), None
    except Exception as e:  # noqa: BLE001 — one statement fails its item, never the checklist; its text can name the login
        code = error_code(e) or 0
    if code not in expected:
        log.info("live source check: %r failed with code %s", sql, code)
    return None, code


async def _refused(client: Any, sql: str) -> bool:
    """Whether the server refused a trial statement as one setting a value the user may
    not set; any other failure counts as not refused."""
    _, code = await _ask(client, sql, expected=checks.REFUSED_CODES)
    return code in checks.REFUSED_CODES


def _number(row: Mapping[str, Any] | None) -> float:
    """A setting's value as a number; 0 for one not read or not numeric."""
    try:
        return float(row["value"]) if row is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


async def _readonly(client: Any, mode: Mapping[str, Any] | None) -> CheckResult:
    """Item 4: `readonly` 1 or 2, and a statement setting it to 0 refused."""
    level = str(mode.get("readonly", "")) if mode is not None else ""
    ok = level in ("1", "2") and await _refused(client, checks.trial("readonly", 0))
    return checks.result("readonly", ok)


async def _limits(client: Any, values: Mapping[str, Mapping[str, Any]] | None) -> CheckResult:
    """Item 6: each limit pinned above 0 and not raisable, each overflow mode `throw` and
    not changeable to `break`, and the client-close switch on."""
    if values is None:
        unread = [" or ".join(g) for g in checks.PINNED_LIMITS]
        detail = [*unread, *checks.OVERFLOW_MODES, checks.CLIENT_CLOSE_CANCELS]
        return checks.result("limits", False, detail=", ".join(detail))
    failing: list[str] = []
    for group in checks.PINNED_LIMITS:
        pinned = next((n for n in group if _number(values.get(n)) > 0), None)
        if pinned is None:
            failing.append(" or ".join(group))
            continue
        raised = checks.raised(str(values[pinned]["value"]))
        if not await _refused(client, checks.trial(pinned, raised)):
            failing.append(pinned)
    for mode in checks.OVERFLOW_MODES:
        row = values.get(mode)
        if row is None or str(row["value"]) != "throw":
            failing.append(mode)
        elif not await _refused(client, checks.trial(mode, "break")):
            failing.append(mode)
    if not checks.flag((values.get(checks.CLIENT_CLOSE_CANCELS) or {}).get("value")):
        failing.append(checks.CLIENT_CLOSE_CANCELS)
    return checks.result("limits", not failing, detail=", ".join(failing))


async def _grants(client: Any, c: Candidate) -> CheckResult:
    """Item 7: read access only (`REMOTE` only with cluster reads), every granted role a
    default role, and system.processes either unreadable or under a row policy."""
    direct, _ = await _ask(client, GRANTS_SQL[0])
    final, _ = await _ask(client, GRANTS_SQL[1])
    roles, _ = await _ask(client, ENABLED_ROLES_SQL)
    plan, code = await _ask(client, PROCESSES_PLAN_SQL, expected={checks.ACCESS_DENIED})
    # A plan that failed for another reason (a timeout, a lost connection) proves nothing.
    unread = plan is None and code != checks.ACCESS_DENIED
    if direct is None or final is None or roles is None or unread:
        return checks.result("grants", False, detail=checks.GRANTS_UNREAD)
    # FINAL repeats the direct lines: each line once, so a role is named once.
    lines = dict.fromkeys(str(next(iter(r.values()))) for r in direct + final if r)
    review = review_grants(
        list(lines),
        roles,
        allow_remote=c.cluster_reads,
        read_access=checks.LIVE_READ_ACCESS,
    )
    limited = plan is None or checks.processes_limited([str(r.get("explain", "")) for r in plan])
    return checks.grants_result(review.refused, review.not_enabled, processes_open=not limited)


def _bounded(row: Mapping[str, Any], *columns: str) -> bool:
    return any(_number({"value": row.get(c)}) > 0 for c in columns)


async def _quota(client: Any) -> CheckResult:
    """Item 8: a quota interval bounds the user's queries, and one bounds its reads."""
    rows, _ = await _ask(client, QUOTA_SQL)
    ok = (
        rows is not None
        and any(_bounded(r, "max_queries", "max_query_selects") for r in rows)
        and any(_bounded(r, "max_read_rows", "max_read_bytes", "max_execution_time") for r in rows)
    )
    return checks.result("quota", ok)


async def _sent(
    client: Any,
    values: Mapping[str, Mapping[str, Any]] | None,
    c: Candidate,
    version: str,
    principal: str,
) -> CheckResult:
    """Item 9: every setting the engine sends is one the user may change, and one
    statement sending them all at Loom's values, tagged as a run's statements are, runs."""
    sent = checks.sent_settings_for(version)
    fixed = (
        list(sent)
        if values is None
        else [n for n in sent if n not in values or checks.flag(values[n]["readonly"])]
    )
    if fixed:
        return checks.result("sent_settings", False, detail=", ".join(fixed))
    pinned = _number(values.get("max_execution_time") if values else None)
    wanted = min(c.limits.max_execution_s, pinned) if pinned > 0 else c.limits.max_execution_s
    _, code = await _ask(
        client,
        checks.sent_statement(version, max(1, int(wanted))),
        # Transport settings, sent as URL parameters: no setting the client library judges.
        settings={
            "query_id": f"loom_check_{uuid.uuid4().hex}_sent",
            "quota_key": digests.principal_tag(principal, secret=settings.jwt_secret),
        },
    )
    return checks.result(
        "sent_settings", code is None, detail="" if code is None else ", ".join(sent)
    )


def _named(obj: str) -> dict[str, str]:
    """An object's two names, as `OBJECT_SQL` binds them."""
    db, table = obj.split(".", 1)
    return {"db": db, "t": table}


async def _objects(client: Any, c: Candidate) -> tuple[CheckResult, str]:
    """Item 10: every allowed object answers a read of no rows and is described by the
    catalogue, read at most `limits.max_in_flight` at once; and the objects' description."""
    reads = await bounded_gather(
        c.limits.max_in_flight,
        (_ask(client, OBJECT_SQL, _named(o), expected=_UNREADABLE.keys()) for o in c.objects),
    )
    listed = {
        "dbs": sorted({o.split(".", 1)[0] for o in c.objects}),
        "objects": list(c.objects),
    }
    tables, _ = await _ask(client, TABLES_SQL, listed)
    columns, _ = await _ask(client, COLUMNS_SQL, listed)
    described = {f"{t['database']}.{t['name']}" for t in tables or ()}
    described |= {f"{r['database']}.{r['table']}" for r in columns or ()}
    failing: list[tuple[str, str]] = []
    for obj, (_, code) in zip(c.objects, reads, strict=True):
        if code is not None:
            failing.append((obj, _UNREADABLE.get(code, "not readable")))
        elif obj not in described:
            failing.append((obj, "its columns are not listed"))
    objects_json = checks.describe_objects(
        c.objects,
        tables or [],
        columns or [],
        attested=c.attested_objects,
        columns_cut=len(columns or ()) >= COLUMNS_READ_MAX,
    )
    result = checks.result(
        "objects",
        not failing,
        detail=checks.name_list([f"{o} ({why})" for o, why in failing]),
        subject=failing[0][0] if failing else "",
    )
    return result, objects_json


async def _profile(client: Any, name: str) -> CheckResult:
    """Item 11: the user has the operator's live settings profile `name` enabled, so its
    statements run under the operator's workload, priority or thread settings."""
    rows, _ = await _ask(client, PROFILE_SQL, {"name": name})
    return checks.profile_result(name, any(checks.flag(r.get("held")) for r in rows or ()))


async def run_read_only_checks(
    client: Any, c: Candidate, version: str, *, principal: str
) -> tuple[list[CheckResult], str]:
    """Items 4 to 11 on the login's `client`: (results, the objects' description as
    JSON)."""
    modes, _ = await _ask(client, MODE_SQL)
    mode = modes[0] if modes else None
    found, _ = await _ask(client, SETTINGS_SQL, {"names": checks.settings_read(version)})
    values = None if found is None else {str(r["name"]): r for r in found}
    results = [
        await _readonly(client, mode),
        checks.result("ddl", mode is not None and not checks.flag(mode.get("allow_ddl"))),
        await _limits(client, values),
        await _grants(client, c),
        await _quota(client),
        await _sent(client, values, c, version, principal),
    ]
    objects, objects_json = await _objects(client, c)
    results.append(objects)
    if profile := settings.ch_profile_live:
        results.append(await _profile(client, profile))
    return results, objects_json


# ---- the golden check (item 12)

# The longest one golden statement runs on the target, in seconds.
# not a setting: a protocol bound, alike on every deployment
GOLDEN_STATEMENT_S: Final = 10


def _golden_settings(op: Operation, principal: str) -> dict[str, Any]:
    """What a golden statement sends: its bound and its tag on the target (the item and
    the operation, never a value), and the transport settings, sent as URL parameters,
    that name the statement and the principal set it runs for."""
    return {
        "max_execution_time": GOLDEN_STATEMENT_S,
        "log_comment": json.dumps({"loom_check": checks.CHECK_ITEMS["golden"].number, "op": op.id}),
        "query_id": f"loom_check_{uuid.uuid4().hex}_golden",
        "quota_key": digests.principal_tag(principal, secret=settings.jwt_secret),
    }


async def _golden(
    client: Any, op: Operation, row: SourceRow, principal: str
) -> tuple[str, str] | None:
    """(code, subject) of one operation that fails the golden check; None when it passes.
    Its statement reads no rows, and only the header is compared."""
    bound = bind(op, op.golden_params, utc_now(), limits=row.limits)
    if not isinstance(bound, Bound):
        return "golden_params_invalid", ""
    try:
        header = await remote_clickhouse.columns(
            client,
            # On lines of its own: a statement that ends in a comment still closes.
            f"SELECT * FROM (\n{statement_of(op)}\n) LIMIT 0",
            bound.values,
            settings=_golden_settings(op, principal),
        )
    except TimeoutError:
        return "timeout", ""
    except Exception as e:  # noqa: BLE001 — one operation fails the check by its code; the driver's text can name the target
        code = error_code(e)
        log.info("live source golden check: operation %s failed with code %s", op.id, code)
        return upstream_class(code), ""
    if checks.golden_result(op.columns, header) is not None:
        return "columns_mismatch", checks.column_difference(op.columns, header)
    return None


async def check_spec(row: SourceRow, spec: Spec, *, deadline: float, principal: str) -> CheckResult:
    """The golden check of `spec` on the stored registration `row`: each operation, at
    most `limits.max_in_flight` at once on one connection to the pinned host, until
    `deadline` (monotonic). A failure names the first operation by id that failed and its
    fixed code (`golden_params_invalid`, `columns_mismatch` with the column at fault in
    `subject`, or the target's error class), an operation not reached by the deadline
    reading `timeout`. A connection that cannot be made fails the item of its cause
    instead, in that item's words: the host (1) for a refused pin, the login (3) for a
    stored credential that cannot be opened or a login that fails. The replica hosts,
    which the check never connects to, pass item 1 too before it connects: an approval
    lists every host of the source for the org's live calls. `principal`: the principal
    set the check runs for, whose tag the target counts its statements under."""
    pinned, (replica_refusal, _) = await asyncio.gather(
        registrations.pin(row), _vetted(row.org, row.replica_hosts)
    )
    if refusal := pinned.refusal or replica_refusal:
        return checks.result("host", False, detail=refusal)
    password = unseal(CREDENTIAL_PURPOSE, row.credential_enc)
    if not password:
        return checks.result("login", False, detail=checks.CREDENTIAL_UNOPENED)
    ops = [spec.operations[i] for i in sorted(spec.operations)]
    outcomes: dict[str, tuple[str, str] | None] = {}

    async def run(client: Any, op: Operation) -> None:
        outcomes[op.id] = await _golden(client, op, row, principal)

    connected = False
    try:
        async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
            async with remote_clickhouse.connection(
                candidate_of(row).connection(), password=password, address=pinned.address
            ) as client:
                connected = True
                await bounded_gather(row.limits.max_in_flight, (run(client, op) for op in ops))
    except TimeoutError:
        if not connected:
            return checks.result("login", False, detail=checks.LOGIN_UNREACHABLE)
        # The operations not reached by the deadline read `timeout`.
    except Exception as e:  # noqa: BLE001 — a failed login fails item 3 by its code; the driver's text can name the target
        log.info("live source golden check: the login failed with code %s", error_code(e))
        return checks.result("login", False, detail=_login_refusal(e))
    for op in ops:
        if (outcome := outcomes.get(op.id, ("timeout", ""))) is not None:
            failure, subject = outcome
            return checks.result("golden", False, detail=failure, operation=op.id, subject=subject)
    return checks.result("golden", True)
