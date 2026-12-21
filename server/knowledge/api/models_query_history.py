"""A namespace's registered ClickHouse sources: read for definition drafts an admin
reviews, or for schema checks only."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from server.operations.base import CREDENTIAL
from server.operations.read_projection import ProjectedRow


class QueryHistoryAddInput(BaseModel):
    """Register a read-only ClickHouse source: for definition drafts from its query log,
    or with `query_log` false for schema checks only."""

    org: str
    namespace: str
    # Registration name within this namespace.
    name: str = Field(min_length=1, max_length=100)
    # ClickHouse host; follows the tracker's host-vetting policy.
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(
        default=8443,
        ge=1,
        le=65535,
        description="The ClickHouse HTTP interface port; default 8443.",
    )
    secure: bool = Field(
        default=True, description="Whether the HTTP connection uses TLS; default true."
    )
    # Read-only ClickHouse account; a drafting source's needs SELECT on system.query_log.
    user: str = Field(min_length=1, max_length=255)
    # Sealed at rest and never returned.
    password: str = Field(max_length=4096, json_schema_extra=CREDENTIAL)
    # Only queries whose databases all belong to this allowlist are considered.
    databases: list[Annotated[str, Field(min_length=1, max_length=255)]] = Field(
        min_length=1, max_length=100
    )
    # Optional configured ClickHouse cluster, read through clusterAllReplicas.
    cluster: str = Field(default="", max_length=255)
    query_log: bool = Field(
        default=True,
        description=(
            "Whether the source's query log is read to draft definitions; false registers "
            "the source for schema checks only. Default true."
        ),
    )


class QueryHistorySource(ProjectedRow):
    name: str
    source_id: str
    kind: Literal["clickhouse_queries"] = "clickhouse_queries"
    host: str
    port: int
    secure: bool
    user: str
    databases: list[str]
    cluster: str = ""
    # False for a source registered for schema checks only: its query log is never read.
    query_log: bool = True
    created_at: datetime


class QueryHistoryListInput(BaseModel):
    """List the namespace's registered query-history sources."""

    fields: list[str] | None = Field(default=None, fail_fast=True)
    org: str
    namespace: str
    limit: int = Field(
        default=50, ge=1, le=1000, description="Registered sources to return, at most; default 50."
    )


class QueryHistoryListOutput(BaseModel):
    # Whether the operator permits drafting sources and query-history turns.
    enabled: bool = False
    sources: list[QueryHistorySource] = Field(default_factory=list)


class QueryHistoryRemoveInput(BaseModel):
    """Remove a query-history source registration from the namespace."""

    org: str
    namespace: str
    name: str = Field(description="The registration name of the query-history source to remove.")


class QueryHistoryRemoveOutput(BaseModel):
    removed: bool
