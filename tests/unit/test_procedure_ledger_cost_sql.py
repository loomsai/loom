"""procedure_ledger.cost_by_revision run on clickhouse-local against the real
`loom.procedure_runs`: the revision numbers in `pool` share one median under the
first of them, and the others keep their own."""

from __future__ import annotations

import pytest

from server.memory.app import procedure_ledger
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _runs(revision: int, *steps: int) -> str:
    # One insert, one session per run: the table drops a repeated identical insert.
    values = ", ".join(
        f"('o', 'ns', 'p:ship', 's{revision}-{i}', [], true, {revision}, {s})"
        for i, s in enumerate(steps)
    )
    return (
        "INSERT INTO loom.procedure_runs (org, namespace, memory_key, session_id, path, ok,"
        f" revision, steps_taken) VALUES {values}"
    )


@pytest.mark.asyncio
async def test_a_pool_shares_one_median_under_its_first_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = LocalCH(
        ddl("procedure_runs"),
        _runs(1, 2, 2, 2),
        _runs(3, 8, 8),
        _runs(4, 5, 5),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    pooled = await procedure_ledger.cost_by_revision(
        org="o", namespace="ns", memory_key="p:ship", pool=[3, 1]
    )
    assert sorted(pooled) == [3, 4]
    assert pooled[3]["samples"] == 5 and pooled[3]["p50_steps"] == 2
    assert pooled[4]["samples"] == 2 and pooled[4]["p50_steps"] == 5

    alone = await procedure_ledger.cost_by_revision(
        org="o", namespace="ns", memory_key="p:ship", pool=[3]
    )
    assert sorted(alone) == [1, 3, 4]
    assert alone[3]["samples"] == 2 and alone[3]["p50_steps"] == 8
