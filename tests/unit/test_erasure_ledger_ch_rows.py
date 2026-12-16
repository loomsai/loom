"""The rows the Postgres erasure ledger takes from ClickHouse's ledger, run as real SQL
on clickhouse-local over the table's own definition."""

from __future__ import annotations

import pytest

from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX
from server.erasure.store import pg_ledger
from tests.unit import clickhouse_local as local

pytestmark = pytest.mark.skipif(local.CLICKHOUSE is None, reason="needs the clickhouse binary")

_ROWS = (
    "INSERT INTO loom.erasure_requests "
    "(id, org, scope_type, scope_value, status, failure_reason, completed_at, version) VALUES "
    "(generateUUIDv4(), 'o', 'namespace', 'completed', 'completed', '', '2030-01-01 00:00:00', 1), "
    "(generateUUIDv4(), 'o', 'namespace', 'abandoned', 'failed', {reason:String}, "
    "'2030-01-02 00:00:00', 1), "
    "(generateUUIDv4(), 'o', 'namespace', 'failed', 'failed', 'a step failed', "
    "'2030-01-03 00:00:00', 1), "
    "(generateUUIDv4(), 'o', 'namespace', 'open', 'in_progress', '', NULL, 1)"
)


def test_an_abandoned_erasure_is_read_with_the_time_it_ended() -> None:
    """Fails when `abandoned_at` reads the select's own alias `completed_at`, which is
    NULL for a failed row: the Postgres ledger would then hold an abandoned erasure as
    open."""
    rows = local.run(
        [local.ddl("erasure_requests"), _ROWS],
        "SELECT scope_value, completed_at, abandoned_at "
        f"FROM ({pg_ledger._CH_ROWS}) ORDER BY scope_value",
        {"reason": ABANDONED_REASON_PREFIX + "5)", "abandoned": ABANDONED_REASON_PREFIX},
    )
    assert {r["scope_value"]: (r["completed_at"], r["abandoned_at"]) for r in rows} == {
        "completed": ("2030-01-01 00:00:00", None),
        "abandoned": (None, "2030-01-02 00:00:00"),
        "failed": (None, None),
        "open": (None, None),
    }
