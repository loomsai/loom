"""The `loom call` rows of "Use Loom without the dashboard" against a live Loom + ClickHouse.

The test reads the page, takes every `loom call <op> ...` it prints for an op of `OPS`,
fills each `<placeholder>` from what its seed produced and runs the command as printed.
A row that names no namespace lands in the token's first namespace, and `<ns>` is that
namespace. It holds the seed: one fact, one run that read it and reports it, and one
problem report about it. A row that exits non-zero, holds a placeholder the seed has no
value for or answers `found: false` fails, and so does an op of `OPS` with no row on
the page. A change that adds a `loom call` row for another read adds its op to `OPS`,
or runs the row in the op's own test file when it needs a seed of its own: the row of
`run.compare_revisions`, which needs two revisions, runs in
`tests/integration/test_run_compare_revisions.py`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._guide_commands import LoomCall, filled, printed_calls
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

PAGE = "docs/guides/without-the-dashboard.md"
OPS = frozenset({"run.reliance", "run.revision_runs"})
HOME, OTHER, KEY = "notes", "team", "deploy-window"


async def _seed(client: httpx.AsyncClient, org: str, token: str, ch: Any) -> dict[str, str]:
    """A fact of `HOME`, a closed run that read it under its id and reports it, and a
    problem report about the fact; the values of the page's placeholders."""

    async def post(op: str, run: str = "", **body: Any) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}"}
        if run:
            headers["X-Loom-Run-Id"] = run
        r = await past_rate_limit(
            lambda: client.post(
                f"/v1/{op}",
                json={"org": org, "namespace": HOME, "agent": "bot", **body},
                headers=headers,
            )
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    await post("memory.set", memory_key=KEY, value="Deploys run on Tuesdays.")
    run = (await post("run.begin", goal="Plan the next deploy"))["run_id"]
    await post("memory.get", run=run, memory_key=KEY)

    async def served() -> bool:
        rows = ch.query(
            "SELECT count() FROM loom.read_receipts WHERE org = {org:String}"
            " AND namespace = {ns:String} AND item_key = {key:String} AND run_id = {run:String}",
            parameters={"org": org, "ns": HOME, "key": KEY, "run": run},
        ).result_rows
        return int(rows[0][0]) > 0

    # A receipt is written after its answer.
    await eventually(served, description=f"the receipt of {KEY} under the run")
    await post("run.complete", run_id=run, status="completed", memories_used=[KEY])
    about = {"kind": "incorrect", "target_kind": "memory", "target_key": KEY}
    filed = await post("knowledge.reports.submit", problem="Deploys moved to Mondays.", **about)
    return {"id": run, "key": KEY, "other": OTHER, "ns": HOME, "report": filed["report_id"]}


async def test_every_loom_call_row_of_the_guides_runs_as_printed(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = printed_calls(PAGE, OPS)
    assert {row[1] for row in rows} == OPS, "an op of the list has no row on the page"

    org = unique_org("guide-rows")
    token = mint_test_token(
        org=org, namespaces=[HOME, OTHER], roles=["writer"], subject="sa:guide-rows"
    )
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
        values = await _seed(client, org, token, ch_client)

    loom = LoomCall(control_plane_url, token, monkeypatch, tmp_path, capsys)
    for row in rows:
        answer = await loom.run(filled(row, values))
        assert answer["found"] is True, f"loom {' '.join(row)} found nothing"
