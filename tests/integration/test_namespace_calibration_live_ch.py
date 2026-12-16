"""A namespace's calibration row reads back as it was written, every stored field included:
the instructions plan's close cut and its two rule percentiles ride the same row as the
search and write gates."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

# Columns of the row that are not CalibrationResult fields.
_ROW_ONLY = {"org", "namespace", "embedder_model", "calibrated_at", "version"}


async def test_namespace_calibration_round_trips_every_stored_field(ch_client: Any) -> None:
    from server.core.ch import get_client
    from server.memory.app import embedder_calibration as ec

    written = ec.derive_thresholds(
        [0.70, 0.80, 0.90],
        [0.40, 0.50, 0.60],
        [0.10, 0.20],
        embedder_model=ec._served_model(),
        rule_paraphrase_cosines=[0.60, 0.70, 0.80],
        rule_distractor_cosines=[0.30, 0.40],
    )
    org, ns = unique_org("ns-calibration"), "team"
    client = get_client()
    await client.connect()
    ec.clear_ns_overrides()
    try:
        await ec.persist_namespace_calibration(org, ns, written)
        read = await ec.get_namespace_calibration(org, ns)
    finally:
        ec.clear_ns_overrides()
        await client.disconnect()

    assert read is not None
    stored = set(ec.namespace_calibration_row(org, ns, written)) - _ROW_ONLY
    assert {"instruction_close_threshold", "rule_paraphrase_p10", "rule_distractor_p90"} <= stored
    for name in sorted(stored):
        assert getattr(read, name) == pytest.approx(getattr(written, name), abs=1e-6), name
    assert read.instruction_close_threshold > 0
