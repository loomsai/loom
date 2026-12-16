"""Wire models of `usage.month`: each org's metered month on this cell and its share of each
line of the cell's bill (docs/operations/billing.md)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class UsageLines(BaseModel):
    """Dollars on each line of a cell's bill: the cell's invoice in `bill`, an org's share
    of it in `dollars`."""

    clickhouse_compute: float = Field(default=0.0, ge=0, description="ClickHouse compute.")
    clickhouse_storage: float = Field(default=0.0, ge=0, description="ClickHouse storage.")
    postgres: float = Field(default=0.0, ge=0, description="The Postgres instances.")
    loom_workers: float = Field(
        default=0.0, ge=0, description="The nodes and volumes of Loom's workers pods."
    )
    loom_web: float = Field(
        default=0.0, ge=0, description="The nodes and volumes of Loom's web pods."
    )
    bucket: float = Field(default=0.0, ge=0, description="The document bucket.")
    network: float = Field(default=0.0, ge=0, description="Network transfer.")


class UsageLaw(BaseModel):
    """The residual law an answer's ClickHouse compute shares were computed with: server
    CPU, µs, that no log row records, charged per read statement, per MiB read and per
    insert (`LOOM_USAGE_COST_CH_*`)."""

    read_statement_us: float = Field(description="Charged per read statement.")
    read_mib_us: float = Field(description="Charged per MiB a read statement read.")
    insert_us: float = Field(description="Charged per insert.")


class UsageMonthInput(BaseModel):
    month: str = Field(description="The UTC month, `YYYY-MM`.")
    orgs: list[str] = Field(
        default_factory=list,
        max_length=1000,
        description="The orgs to answer for; empty answers every org with meter rows in the "
        "month. A share is always of the whole cell's line.",
    )
    bill: UsageLines | None = Field(
        default=None, description="The cell's invoice lines, to answer each org's dollars."
    )


class UsageOrg(BaseModel):
    org: str = Field(description="The org.")
    meters: dict[str, int] = Field(
        description="Each meter's month total: requests by SLO class, model spend in nano-USD "
        "and, under the Postgres authority, the store meters."
    )
    model_spend_usd: float = Field(
        description="Metered model spend (`provider.cost_nano_usd`), Loom's own estimates included."
    )
    shares: dict[str, float] = Field(
        description="The org's fraction of each bill line; empty when the store lines are "
        "not metered (`store_shares` false)."
    )
    dollars: UsageLines | None = Field(
        default=None,
        description="With `bill`, when the store lines are metered: the org's share of each "
        "line in dollars.",
    )
    total_usd: float | None = Field(
        default=None,
        description="With `dollars`: its lines plus `model_spend_usd`.",
    )


class UsageMonthOutput(BaseModel):
    month: str = Field(description="The month answered, `YYYY-MM`.")
    cell: str = Field(description="The cell that answered (LOOM_CELL); empty without cells.")
    store_shares: bool = Field(
        description="Whether the store lines are metered: under the Postgres authority. "
        "ClickHouse-only answers request and spend meters alone."
    )
    note: str = Field(default="", description="What the answer leaves out, when it does.")
    law: UsageLaw | None = Field(
        default=None,
        description="With `store_shares`: the residual law the ClickHouse compute shares "
        "were computed with. The settings may be refit later, so an invoice keeps it.",
    )
    unattributed_cpu_fraction: float = Field(
        description="The part of ClickHouse compute no org's meter names, split among the "
        "orgs in proportion."
    )
    fallback_lines: list[str] = Field(
        default_factory=list,
        description="Lines no org had a weight in this month, split by ClickHouse compute instead.",
    )
    partial_hours: list[str] = Field(
        description="Due hours of the month the hourly rollup has not written "
        "(`YYYY-MM-DDTHH:00:00Z`): their ClickHouse work is in no share."
    )
    unproven: list[str] = Field(
        description="The lines whose split rule is not measured against each org's real use."
    )
    orgs: list[UsageOrg] = Field(description="Each org's month, by name.")
