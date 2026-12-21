"""Admin registration of a read-only ClickHouse source of a namespace.

A registration has one of two forms, fixed for its `source_id`. A drafting source
(`query_log` true) is read by the query-history worker: it needs the deployment's
drafting switch and a credential that reads `system.query_log`. A source for schema
checks only (`query_log` false) is never read for drafts and starts no model call: it
needs neither, and names no cluster. Both forms pass the read-only grant review.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import lease_writes, leases, remote_ch
from server.core.ch import get_client
from server.core.ch_errors import error_code
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import ErasureRunningError, OverloadedError, ValidationError
from server.core.listed_names import quoted_scope
from server.core.secrets_at_rest import resealed, seal, unseal
from server.knowledge.api.models_query_history import (
    QueryHistoryAddInput,
    QueryHistoryListInput,
    QueryHistoryListOutput,
    QueryHistoryRemoveInput,
    QueryHistoryRemoveOutput,
    QueryHistorySource,
)
from server.knowledge.app.gaps import erasure_since
from server.knowledge.store import query_history as repo
from server.knowledge.store import query_history_remote as remote
from server.memory.app.definition_review import require_draft_fleet
from server.memory.app.provenance import writer_actor
from server.memory.domain.provenance import source_class_for
from server.operations.read_projection import project_rows
from server.settings import settings
from server.tracker.app.onboarding import review_grants

# ClickHouse's ACCESS_DENIED: no grant on the log, a grant by column that leaves out
# `tables` or `columns`, or no REMOTE on a cluster source.
_ACCESS_DENIED = 497
# ClickHouse's UNKNOWN_TABLE: `system.query_log` is the one table the probe reads that a
# server can be configured without.
_UNKNOWN_TABLE = 60
_UNREACHABLE = "the source could not be reached"
# The first build whose worker leaves a source for schema checks only unread: the
# number of the migration that adds `query_log`
# (tests/unit/test_query_history_add_refusals.py ties it to the file).
QUERY_LOG_MIGRATION = 158
# not a setting: how long a one-off `loom secrets reseal` waits out an add or remove
_RESEAL_WAIT_S = 5.0


async def require_check_only_fleet() -> None:
    """Refuse a source for schema checks only while a live replica predates the column:
    that replica ignores the field and its worker reads every live source. An unread
    fleet refuses."""
    from server.auth.machines import fleet_at

    if not await fleet_at(get_client(), QUERY_LOG_MIGRATION):
        raise OverloadedError(
            "not every replica knows a source for schema checks only; retry after the rollout",
            retry_after_s=30,
        )


def _probe_refusal(e: DatabaseError | TimeoutError) -> str | None:
    """The sentence for a probe failure the caller corrects, None for any other. It is
    read from the driver's exception type and ClickHouse's code, and its words are fixed:
    the driver's text names the account and the address, and can hold a credential."""
    match remote_ch.failure(e):
        case "auth":
            return "the source refused the login"
        case "unreachable":
            return _UNREACHABLE
    if isinstance(e, DatabaseError) and e.code == _UNKNOWN_TABLE:
        return "the source has no readable query log"
    return None


def source_view(row: dict[str, Any]) -> QueryHistorySource:
    return QueryHistorySource.model_validate({**row, "source_id": str(row["source_id"])})


def source_audit_subject(input: Any, response: Any) -> dict[str, str]:
    return {"org": input.org, "namespace": input.namespace, "name": input.name}


async def probe(row: dict[str, Any]) -> None:
    async with remote.connection(row) as client:
        direct = await remote.query(client, "SHOW GRANTS")
        inherited = await remote.query(client, "SHOW GRANTS FINAL")
        roles = await remote.query(
            client, "SELECT role_name, with_admin_option FROM system.enabled_roles"
        )
        grants = review_grants(
            [str(next(iter(r.values()))) for r in direct + inherited if r],
            roles,
            allow_remote=bool(row["cluster"]),
        )
        if not grants.read_only:
            raise ValidationError(
                "query history requires a read-only credential: " + grants.refusal(row["user"])
            )
        if not row["query_log"]:
            # A source for schema checks only: the query log is never read, so the
            # credential needs no grant on it.
            return
        # Verify this credential can read the required log columns and the chosen cluster.
        try:
            await remote.query(
                client,
                remote.group_sql(bool(row["cluster"])),
                {
                    "cluster": row["cluster"],
                    "databases": row["databases"],
                    "days": 1,
                    "k": 3,
                    "lim": 1,
                },
            )
        except Exception as e:  # only the source's refusal is reworded; the rest re-raises
            if error_code(e) != _ACCESS_DENIED:
                raise
            # Fixed words: the driver's text names the account and the statement.
            raise ValidationError(
                "query history requires SELECT on system.query_log, "
                "its tables and columns included"
                + (", and REMOTE to read the cluster" if row["cluster"] else "")
            ) from e


async def handle_add(input: QueryHistoryAddInput) -> QueryHistorySource:
    started = int(time.time())
    await require_draft_fleet()
    if not input.query_log:
        await require_check_only_fleet()
        if input.cluster:
            raise ValidationError("cluster: a source for schema checks only names no cluster")
    elif not settings.knowledge_query_history_enabled:
        raise ValidationError("query history is disabled on this deployment")
    if not input.name.strip() or any(not d.strip() for d in input.databases):
        raise ValidationError("a source name and database names must not be blank")
    row = {
        "org": input.org,
        "namespace": input.namespace,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "name": input.name,
        "source_id": str(uuid.uuid4()),
        "host": input.host,
        "port": input.port,
        "secure": input.secure,
        "user": input.user,
        "password_enc": seal(remote.PASSWORD_PURPOSE, input.password),
        "cluster": input.cluster,
        "databases": sorted(set(input.databases)),
        "actor": writer_actor("explicit"),
        "source_class": source_class_for(default="asserted"),
        "created_at": naive_utc_now_seconds(),
        "tombstoned_at": None,
        "version": time.time_ns(),
        "query_log": input.query_log,
    }
    try:
        await probe(row)
    except (DatabaseError, TimeoutError) as e:
        refusal = _probe_refusal(e)
        if refusal is None:
            raise
        # `from None`: a traceback of the refusal does not print the driver's text either.
        raise ValidationError(refusal) from None
    async with _registry_lease(input.org, input.namespace):
        old = await repo.find(input.org, input.namespace, input.name)
        if old is not None and old["tombstoned_at"] is None:
            raise ValidationError(
                "that source is registered; remove it before registering it again"
            )
        if (
            len(
                await repo.list_sources(
                    input.org, input.namespace, settings.knowledge_query_history_max_sources
                )
            )
            >= settings.knowledge_query_history_max_sources
        ):
            raise ValidationError("the namespace has reached its query-history source limit")
        await require_draft_fleet()
        if not input.query_log:
            await require_check_only_fleet()
        row["version"] = await repo.next_source_version(input.org, input.namespace, input.name)
        await _persist(row, started)
    return source_view(row)


async def handle_list(input: QueryHistoryListInput) -> QueryHistoryListOutput:
    return QueryHistoryListOutput(
        enabled=settings.knowledge_query_history_enabled,
        sources=project_rows(
            [
                source_view(r)
                for r in await repo.list_sources(input.org, input.namespace, input.limit)
            ],
            QueryHistorySource,
            input.fields,
            always=frozenset({"name", "source_id"}),
        ),
    )


async def handle_remove(input: QueryHistoryRemoveInput) -> QueryHistoryRemoveOutput:
    started = int(time.time())
    async with _registry_lease(input.org, input.namespace):
        row = await repo.find(input.org, input.namespace, input.name)
        if row is None or row["tombstoned_at"] is not None:
            return QueryHistoryRemoveOutput(removed=False)
        await _persist(
            {
                **row,
                "actor": writer_actor("explicit"),
                "source_class": source_class_for(default="asserted"),
                "password_enc": "",
                "tombstoned_at": naive_utc_now_seconds(),
                "version": await repo.next_source_version(input.org, input.namespace, input.name),
            },
            started,
        )
    return QueryHistoryRemoveOutput(removed=True)


async def reseal_registry(*, dry_run: bool, ch: Any) -> tuple[int, list[str]]:
    """`loom secrets reseal` of the registered passwords. A namespace erasure deletes the
    namespace's rows, so each row is sealed again from a re-read under its namespace's
    lease and written only while no erasure has reached the namespace since: a row erased
    since the scan is not written back. Such an erasure stops the reseal with
    ERASURE_RUNNING naming the namespace, and a lease held past its wait with OVERLOADED;
    either way, run it again. How many were resealed (with `dry_run`, would be), and the
    keys of those neither root opens."""
    count = 0
    lost: list[str] = []
    for seen in await repo.sealed_keys(ch=ch):
        org, namespace, name = seen["org"], seen["namespace"], seen["name"]
        started = int(time.time())
        async with _registry_lease(org, namespace, wait_s=_RESEAL_WAIT_S, ch=ch):
            row = await repo.find(org, namespace, name, ch=ch)
            if row is None or not row["password_enc"]:
                continue
            new = resealed(remote.PASSWORD_PURPOSE, row["password_enc"])
            if new is None:
                if not unseal(remote.PASSWORD_PURPOSE, row["password_enc"], warn=False):
                    lost.append(f"{org}/{namespace}/{name}")
                continue
            # The lease orders this write after every other write of the row.
            row = {**row, "password_enc": new, "version": int(row["version"]) + 1}
            if not (dry_run or await _write(row, started, ch=ch)):
                # `--check` counts the row until the erasure deletes it.
                raise ErasureRunningError(
                    f"an erasure of {quoted_scope(org, namespace)} may still run, or the "
                    "erasure ledger could not be read; reseal again once it finishes"
                )
            count += 1
    return count, lost


@contextlib.asynccontextmanager
async def _registry_lease(
    org: str, namespace: str, *, wait_s: float = 0.0, ch: Any = None
) -> AsyncIterator[None]:
    """Hold the lease that orders every write of a namespace's registrations; OVERLOADED
    while another holder keeps it past `wait_s`."""
    async with leases.holding(
        f"query_history.sources/{org}/{namespace}", ttl_s=30, wait_s=wait_s, ch=ch
    ) as held:
        if not held:
            raise OverloadedError("query-history sources are being changed", retry_after_s=1)
        yield


async def _persist(row: dict[str, Any], started: int) -> None:
    if not await _write(row, started):
        raise ValidationError("an erasure reached this namespace; retry the source change")


async def _write(row: dict[str, Any], started: int, *, ch: Any = None) -> bool:
    """Insert `row` under its org's writer fence, which the registry's eraser takes too,
    unless an erasure reached its namespace since `started`; whether it was written."""
    org, namespace = row["org"], row["namespace"]
    async with lease_writes.fenced(f"query_history.writer/{org}", ch=ch) as uncertain:
        if await erasure_since(org, namespace, started, set()):
            return False
        uncertain(True)
        await repo.insert(row, ch=ch)
        uncertain(False)
    return True
