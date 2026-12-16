"""memory.for_file and memory.stack under the Postgres memory authority while ClickHouse
trails: a row whose head the authority has moved past is dropped and counted in
`stale_dropped`. Run against a server of LOOM_STORAGE_AUTHORITY=postgres; skipped
otherwise."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import pytest

from tests.integration.test_pg_authority import (
    _published,
    _published_or_delivered,
    _unpublished,
)
from tests.integration.test_pg_authority import call as call
from tests.integration.test_pg_authority import org as org
from tests.integration.test_pg_authority import pg_authority as pg_authority
from tests.integration.test_pg_authority import pg_conn as pg_conn

pytestmark = pytest.mark.asyncio

_PATH = "src/sync/lock_order.py"


async def test_with_the_projector_paused_rewritten_rows_are_dropped_and_counted(
    call: Any, pg_conn: Any, org: str
) -> None:
    """Three pinned rules name one file. Two are rewritten in the authority, their
    revisions committed and left unpublished, so ClickHouse still holds the old text.
    The file read and the stack serve the third rule alone, none of the old text, and
    each counts the two trailing rows; once the revisions are published both serve the
    new text and count 0. Fails when a dropped row is not counted, and when a trailing
    row's old text is served."""
    from server.core.hashing import sha256_value
    from server.memory.store import pg_memory

    ns = f"pg-{uuid.uuid4().hex[:8]}"
    tag = uuid.uuid4().hex[:6]
    old = {
        "rules/lock": f"Take the registry lock before the cache lock in {_PATH} ({tag}).",
        "rules/template": f"{_PATH} is generated from a template, so edit the template ({tag}).",
        "rules/bench": f"Benchmarks of {_PATH} run with eight threads ({tag}).",
    }
    new = {
        "rules/lock": f"The cache lock comes first in {_PATH} since the split ({tag}).",
        "rules/template": f"{_PATH} is written by hand and has no template ({tag}).",
    }
    for key, value in old.items():
        pinned = await call(
            "memory.pin", {"namespace": ns, "agent": "a", "memory_key": key, "value": value}
        )
        assert pinned.status_code == 200, pinned.text
    await _published(pg_conn, org)

    async def reads() -> tuple[dict[str, Any], dict[str, Any]]:
        file = await call("memory.for_file", {"namespace": ns, "path": _PATH})
        stack = await call("memory.stack", {"namespace": ns, "agent": "a"})
        assert file.status_code == 200, file.text
        assert stack.status_code == 200, stack.text
        return file.json(), stack.json()

    def served(file: dict[str, Any], stack: dict[str, Any]) -> tuple[set[str], set[str]]:
        return (
            {h["memory_key"] for h in file["hits"]},
            {e["memory_key"] for e in stack["entries"] if e["section"] == "pinned"},
        )

    file, stack = await reads()
    assert served(file, stack) == (set(old), set(old))
    assert file["stale_dropped"] == 0 and stack["stale_dropped"] == 0

    # Each rewrite is the key's head; its delivery is owed and leased for an hour, so
    # ClickHouse keeps the revision before it while the reads run.
    for key, value in new.items():
        await _unpublished(
            pg_conn,
            org,
            ns,
            key,
            {"value": json.dumps(value), "content_sha256": sha256_value(value)},
            pg_memory.MEMORY_ROW,
            timedelta(hours=1),
        )
    file, stack = await reads()
    assert served(file, stack) == ({"rules/bench"}, {"rules/bench"})
    assert file["total"] == 1 and file["stale_dropped"] == 2
    assert stack["section_counts"]["pinned"] == 1 and stack["stale_dropped"] == 2
    for answer in (json.dumps(file), json.dumps(stack)):
        assert old["rules/bench"] in answer
        for key in new:
            assert old[key] not in answer and new[key] not in answer

    # The leases run out and the owed revisions are published, as the delivery worker
    # publishes them.
    await pg_conn.execute(
        "UPDATE loom.memory_deliveries SET lease_until = now() - interval '1 second' "
        "WHERE org = $1 AND NOT settled",
        org,
    )
    await _published_or_delivered(pg_conn, org)
    file, stack = await reads()
    assert served(file, stack) == (set(old), set(old))
    assert file["stale_dropped"] == 0 and stack["stale_dropped"] == 0
    for answer in (json.dumps(file), json.dumps(stack)):
        for key in new:
            assert new[key] in answer and old[key] not in answer
