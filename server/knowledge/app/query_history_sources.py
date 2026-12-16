"""Admin registration of a read-only ClickHouse source of a namespace.

A registration has one of two forms, fixed for its `source_id`. A drafting source
(`query_log` true) is read by the query-history worker: it needs the deployment's
drafting switch and a credential that reads `system.query_log`. A source for schema
checks only (`query_log` false) is never read for drafts and starts no model call: it
needs neither, and names no cluster. Both forms pass the read-only grant review.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import aiohttp
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.core import lease_writes, leases
from server.core.ch import get_client
from server.core.ch_errors import error_code
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import OverloadedError, ValidationError
from server.core.schema.preflight import AUTH_FAILED
from server.core.secrets_at_rest import seal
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
    if isinstance(e, TimeoutError):  # the probe's own deadline on the connection or a read
        return _UNREACHABLE
    if e.code in AUTH_FAILED:
        return "the source refused the login"
    if e.code == _UNKNOWN_TABLE:
        return "the source has no readable query log"
    # The driver raises OperationalError from its transport's error for an address with
    # no route, a refused or dropped connection, a failed TLS handshake and a timeout. A
    # proxy's status and the source's own states have no such cause.
    if isinstance(e, OperationalError) and isinstance(
        e.__cause__, aiohttp.ClientConnectionError | TimeoutError
    ):
        return _UNREACHABLE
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
    async with leases.holding(
        f"query_history.sources/{input.org}/{input.namespace}", ttl_s=30
    ) as held:
        if not held:
            raise OverloadedError("query-history sources are being changed", retry_after_s=1)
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
    async with leases.holding(
        f"query_history.sources/{input.org}/{input.namespace}", ttl_s=30
    ) as held:
        if not held:
            raise OverloadedError("query-history sources are being changed", retry_after_s=1)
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


async def _persist(row: dict[str, Any], started: int) -> None:
    org, namespace = row["org"], row["namespace"]
    async with lease_writes.fenced(f"query_history.writer/{org}") as uncertain:
        if await erasure_since(org, namespace, started, set()):
            raise ValidationError("an erasure reached this namespace; retry the source change")
        uncertain(True)
        await repo.insert(row)
        uncertain(False)
