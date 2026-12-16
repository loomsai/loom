"""Operator health and repair recommendation surface."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from server.insights.domain.objectives import BurnState, ObjectiveName


class OpsHealthInput(BaseModel):
    org: str
    namespace: str | None = None


class OpsHealthCheck(BaseModel):
    name: str
    status: Literal["ok", "warn", "fail"]
    detail: str = ""
    data: dict[str, Any] = {}
    repair: str = ""


class OpsHealthOutput(BaseModel):
    # One entry per health check (schema contracts, embedding stubs, parts, op mix, workers,
    # ...), each with its status and, when not `ok`, a suggested repair.
    checks: list[OpsHealthCheck]
    # Per background worker in this process: last run time, duration, outcome, the last
    # error's kind (`last_error_kind`), consecutive failures and total runs; empty before
    # any worker has run. The error's text is in `/v1/admin/workers.status`.
    worker_status: dict[str, dict[str, Any]] = {}
    # `fail` when any check failed, else `warn` when any warned, else `ok`.
    overall: Literal["ok", "warn", "fail"]


class ProjectionFailureListInput(BaseModel):
    org: str
    namespace: str | None = None
    # Only failures of this projection (the derived table, such as `memory_chunks` or
    # `entity_edges`); empty lists every projection.
    projection: str = ""
    # `active` lists open failures, `resolved` repaired ones, `abandoned` those the
    # repair gave up on (the reason is in `error_message`), empty all of them.
    status: Literal["active", "resolved", "abandoned", ""] = "active"
    # At most this many failures, newest first; 1 to 1000.
    limit: int = Field(default=100, ge=1, le=1000)


class ProjectionFailureRow(BaseModel):
    failure_id: str
    org: str
    namespace: str
    agent: str = ""
    projection: str
    source_operation: str = ""
    source_resource_id: str = ""
    memory_keys: list[str] = Field(default_factory=list)
    # The exception's kind, or `-` for a reason Loom recorded as text.
    error_type: str = ""
    # A Loom-written reason whole; for an exception, `abandoned: <reason>` once a retry
    # gave up on the row, `""` otherwise (its text stays in the table for an operator).
    error_message: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    status: str = "active"
    created_at: str | None = None
    resolved_at: str | None = None


class ProjectionFailureListOutput(BaseModel):
    # The recorded failures matching the filters, newest first.
    rows: list[ProjectionFailureRow]
    # Number of rows returned (not the count beyond `limit`).
    total: int


class ProjectionFailureResolveInput(BaseModel):
    org: str
    # The failures to mark resolved without retrying them, 1 to 500 ids.
    failure_ids: list[str] = Field(..., min_length=1, max_length=500)


class ProjectionFailureResolveOutput(BaseModel):
    # Non-empty ids submitted for resolution; ids that match no active failure are counted.
    resolved: int


class ProjectionFailureRetryInput(BaseModel):
    org: str
    namespace: str | None = None
    # Only retry failures of this projection; empty retries every projection.
    projection: str = ""
    # At most this many active failures are retried, newest first; 1 to 1000.
    limit: int = Field(default=50, ge=1, le=1000)


class ProjectionFailureRetryRow(BaseModel):
    failure_id: str
    projection: str
    retried: bool
    resolved: bool
    # Given up on: no retry can do the work, `reason` says why; it left the active queue.
    abandoned: bool = False
    reason: str = ""
    error: str = ""


class ProjectionFailureRetryOutput(BaseModel):
    # One entry per failure attempted, with whether it was retried and resolved and why not.
    results: list[ProjectionFailureRetryRow] = Field(default_factory=list)
    # Failures whose projection has a retry path and was attempted.
    retried: int
    # Failures whose retry succeeded and which are now marked resolved.
    resolved: int
    # Failures the retry gave up on, now marked abandoned.
    abandoned: int = 0


# ============================================================
# ops.capabilities — the deployment-level catalogue
# ============================================================


class OpsCapabilitiesInput(BaseModel):
    """Identity is optional: a client discovers the surface with whatever
    token it holds (role check only; no namespace is addressed)."""

    org: str = ""
    consumer: str = Field(default="", max_length=64)


class OpCapability(BaseModel):
    name: str
    path: str
    mcp_tool: str
    mcp_tier: Literal["core", "code", "extended", "hidden"]
    required_role: str
    # The p99 latency target the op is built to: the build's own, the same on every
    # deployment.
    budget_p99_ms: int
    # Additive: the p99 target of each request shape the op prices apart; a request of no
    # shape listed here is priced at `budget_p99_ms`.
    shape_budgets_p99_ms: dict[str, int] = Field(default_factory=dict)
    # Additive: this deployment's p99 target for requests of the consumer this one resolves
    # to, the declared budget after its overrides and `latency_budget_multiplier`. 0 or less
    # (an override of 0, or a multiplier of 0 or below) or absent (an older build): none
    # usable, read `budget_p99_ms`.
    held_budget_ms: int = 0
    # Additive: `held_budget_ms` for each of `shape_budgets_p99_ms`.
    held_shape_budgets_ms: dict[str, int] = Field(default_factory=dict)
    idempotent: bool
    audit: bool
    request_fields: list[str] = Field(default_factory=list)
    response_fields: list[str] = Field(default_factory=list)
    # Additive: every MCP toolset whose listing carries the op; empty for a hidden op
    # off the assistant roster.
    toolsets: list[str] = Field(default_factory=list)


class ExtractorRoute(BaseModel):
    """One configured document extractor service a checked format (DOCX, HTML, PDF)
    goes to."""

    # The setting that names it (`LOOM_DOCUMENT_EXTRACTOR_URL`, or a key of
    # `LOOM_DOCUMENT_EXTRACTORS_JSON`); never its URL.
    setting: str
    # The checked formats it extracts.
    formats: list[str] = Field(default_factory=list)
    # Whether it detects hidden text; None while its capabilities were not read.
    hidden_text: bool | None = None


class OpsCapabilitiesOutput(BaseModel):
    """Every served operation with its required role, latency budget,
    request fields and MCP tier, and the build that serves them. A client
    reads `request_fields[op]` once instead of probing a route with a 404, and
    sets its timeout for an op with headroom above `held_budget_ms`, the p99
    target the deployment holds its requests to."""

    # The git commit the serving image was built from; empty in a source run.
    build_commit: str = ""
    # The wire schema version, as the `X-Schema-Version` header names it.
    schema_version: str = ""
    # Every registered operation, sorted by name, hidden ones included.
    ops: list[OpCapability] = Field(default_factory=list)
    # Every field of every request model that names the consumer — the
    # tag stored on every ledger row.
    consumer_field: str = "consumer"
    # Additive: the extractor services the checked formats go to, from this process's
    # last read of their capabilities; empty before the first read or with none set.
    extractors: list[ExtractorRoute] = Field(default_factory=list)
    # Additive: the checked formats whose extractor does not detect hidden text: their
    # documents are not checked, and text hidden in them reaches agents.
    hidden_text_unchecked: list[str] = Field(default_factory=list)


# ============================================================
# ops.incidents — what is failing now, for any caller
# ============================================================


class OpsIncidentsInput(BaseModel):
    """Whether Loom is degraded now, from its checks, providers, workers and calls.

    It lists failing readiness checks, providers and workers, and the share of the org's
    calls that failed on the server; beside them, the org's document sources whose last
    sync failed. Only a caller that reads the org whole (an org admin over `*`, a platform
    admin) reads the calls and the sources, and for an org admin the sources leave out the
    collections it holds no grant for; `requests` and `sources.read` say whether they were
    read.
    Identity is optional: the org is the token's (role check only; no namespace is
    addressed)."""

    org: str = ""


class OpsIncident(BaseModel):
    # `readiness` (a check this server must pass to take traffic, such as `clickhouse`,
    # also listed when this server's own `SELECT 1` fails),
    # `provider` (an embedder, model, reranker or other dependency whose last call this
    # server made failed), `worker` (a background loop with failed passes in a row) or
    # `requests` (the org's calls of one SLO class failing on the server's side).
    kind: Literal["readiness", "provider", "worker", "requests"]
    # Which one: the readiness check, the provider, the worker or the SLO class
    # (`code`, `search`, `read`, `write`, `admin`).
    subject: str
    # `error` when calls fail or answer without the part that failed; `warn` when
    # answers are thinner or staler than normal.
    severity: Literal["warn", "error"]
    # What is failing, in one line: the readiness check's reason, the provider's error
    # kind, the worker's streak and its last error's kind, or the class's failed and total
    # calls; never a provider's or a worker's error text.
    detail: str
    # Seconds since the failure was last seen; null when its source keeps no time.
    age_s: float | None = None


OrgRead = Literal["read", "not_permitted", "unread"]


class OpsFailingSource(BaseModel):
    # The namespace the source's documents live in.
    namespace: str
    # The source's name, as `knowledge.source.list` lists it.
    name: str
    # How its last sync turn ended: `failed`, `rate_limited` or `credential_invalid`.
    status: str


class OpsIncidentSources(BaseModel):
    """The org's own document sources whose last sync turn failed.

    Those every reader of their namespace sees, never a mirrored one, in the namespaces
    and the collections the caller reads. A source's failure is its own (its
    `sync.status` in `knowledge.source.list`), so it never makes `status` `degraded` by
    itself: a revoked credential is its org's to fix, not a Loom outage. The Knowledge
    page, under "Source failures and the worker's health", says when the sync worker
    itself is listed."""

    # Sources whose last turn failed; 0 unless `read` is `read`.
    failing: int = 0
    # At most 5 of them, the latest failure first.
    sample: list[OpsFailingSource] = Field(default_factory=list)
    # Whether they were read, as for `requests`: `read`; `not_permitted` when the call
    # names no single org or the caller does not read the org whole; `unread` when they,
    # the restricted set, a restricted namespace's grant or the caller's collection
    # grants could not be read, or a platform admin's tenancy check refused.
    read: OrgRead = "unread"


class OpsObjective(BaseModel):
    """One request objective by the chart's thresholds and windows, for the caller's org.

    It leaves out `ops.incidents`' own polls and has no pending period; no state makes
    `status` `degraded`."""

    # `latency`: 99% of an SLO class's ok calls within their op's latency budget;
    # `server_faults`: 99.9% of the org's calls without a server fault; both over 30 days.
    objective: ObjectiveName
    # The SLO class of a `latency` row (`code`, `search`, `read`, `write` or `admin`); empty
    # for `server_faults`, which counts every class.
    slo_class: str
    # Calls the objective counted in the last hour: ok calls for `latency`, every call for
    # `server_faults`.
    calls: int
    # Of those, the calls that missed it: over their op's latency budget, or failed on the
    # server.
    missed: int
    # The hour's share of missed calls over the share the objective allows (1% or 0.1%).
    burn: float
    # `fast_burn` when the share passes 14.4 times the allowed one over the last hour and 5
    # minutes, `slow_burn` when it passes 6 times over 6 hours and 30 minutes, the long
    # window holding 20 ok calls (`latency`) or 5 failures (`server_faults`); else `within`.
    state: BurnState


class OpsIncidentsOutput(BaseModel):
    """The deployment's current incidents, as the server that answers sees them. A
    client polls it, through `loom_op` over MCP, to tell a Loom outage from an empty
    answer. Nothing here names another org."""

    # `degraded` when an incident is listed, else `ok`; failing `sources` are no incident.
    status: Literal["ok", "degraded"]
    # Errors first, at most 20.
    incidents: list[OpsIncident] = Field(default_factory=list)
    # Minutes of history a `provider` or `requests` incident reads.
    window_minutes: int
    # Whether the org's call counts were read, so `ok` covers its calls only with `read`:
    # `not_permitted` when the call names no single org or the caller does not read the
    # org whole (a member, a narrowed, pinned or delegated token, a restricted namespace
    # hidden from it); `unread` when the counts, the restricted set or a restricted
    # namespace's grant could not be read.
    requests: OrgRead
    # The org's document sources whose last sync failed, for its admin to fix; by
    # default none, unread (`{failing: 0, sample: [], read: "unread"}`).
    sources: OpsIncidentSources = Field(default_factory=OpsIncidentSources)
    # The org's request objectives when `requests` is `read` on a ClickHouse-only
    # deployment: `server_faults` once the org has calls in the last 6 hours, then `latency`
    # for each SLO class with ok calls in them; null otherwise (under the Postgres authority
    # the chart's burn-rate alerts hold the objectives).
    objectives: list[OpsObjective] | None = None
