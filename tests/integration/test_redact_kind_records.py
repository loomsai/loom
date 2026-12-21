"""memory.redact of a hypothesis's or an experiment's historical version deletes the record
written with it, through the wire and against the stored rows.

Each record op writes the version's row and a record of the same fields; recording the key
again with new text writes a second version and a second record. After the first version
is redacted no record table holds a row of its record and none holds its claim or result
text, the second record reads as written, and a repeat deletes nothing.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

ORG = unique_org("redact-kinds")
AGENT = "a"
# Where each record table names a record.
_RECORD_TABLES = {
    "loom.memory_records": "record_id = {rid:UUID}",
    "loom.memory_record_versions": "record_id = {rid:UUID}",
    "loom.memory_record_fields": "record_id = {rid:UUID}",
}
# Each kind's record op, its fixed fields, and the field whose text each record changes.
_KINDS = {
    "hypothesis": (
        "hypothesis.record",
        {"name": "warm cache", "refutation_criterion": "the p50 stays within 5%"},
        "claim",
    ),
    "experiment": (
        "experiment.record",
        {"name": "warm cache run", "tried": "Deployed twice to staging", "status": "done"},
        "result",
    ),
}


def _ok(base: str, token: str, op: str, payload: dict[str, Any]) -> dict[str, Any]:
    with httpx.Client(base_url=base, timeout=60.0) as c:
        r = c.post(f"/v1/{op}", json=payload, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, (op, r.status_code, r.text)
    body: dict[str, Any] = r.json()
    return body


def _stored(ch: Any, record_id: str) -> dict[str, int]:
    """The rows each record table holds of `record_id`, read without FINAL: a deleted row
    is in no part's result."""
    counts = {}
    for table, names in _RECORD_TABLES.items():
        result = ch.query(
            f"SELECT count() FROM {table} WHERE org = {{org:String}} AND {names}",
            parameters={"org": ORG, "rid": record_id},
        )
        counts[table] = int(result.result_rows[0][0])
    return counts


def _holding(ch: Any, ns: str, text: str) -> dict[str, int]:
    """The rows of each record table in `ns` whose stored text holds `text`."""
    columns = {
        "loom.memory_records": "record_json",
        "loom.memory_record_versions": "record_json",
        "loom.memory_record_fields": "value_string",
    }
    counts = {}
    for table, column in columns.items():
        result = ch.query(
            f"SELECT count() FROM {table} WHERE org = {{org:String}} "
            f"AND namespace = {{ns:String}} AND position({column}, {{text:String}}) > 0",
            parameters={"org": ORG, "ns": ns, "text": text},
        )
        counts[table] = int(result.result_rows[0][0])
    return counts


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_redacting_a_kinds_first_version_deletes_its_record(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, kind: str
) -> None:
    op, fixed, field = _KINDS[kind]
    ns = f"kinds-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    ident = {"org": ORG, "namespace": ns, "agent": AGENT}
    texts = [f"first {kind} text {uuid.uuid4().hex[:8]}", f"second {kind} text"]
    written = [_ok(control_plane_url, token, op, {**ident, **fixed, field: t}) for t in texts]
    key = written[0]["memory_key"]
    first, second = (w["record_id"] for w in written)
    assert first != second and written[1]["superseded_prior"] is True
    assert all(n > 0 for n in _stored(ch_client, first).values())

    history = _ok(control_plane_url, token, "memory.history", {**ident, "memory_key": key})["rows"]
    stating = [v for v in history if texts[0] in str(v["value"])]
    target = min(stating, key=lambda v: int(v["version"]))
    redact = {
        "org": ORG,
        "memory_id": target["memory_id"],
        "version": target["version"],
        "reason": "names a person",
        "redacted_by": "test",
    }
    out = _ok(control_plane_url, token, "memory.redact", redact)
    assert out["redacted"] is True and out["records_deleted"] == 1, out

    assert _stored(ch_client, first) == dict.fromkeys(_RECORD_TABLES, 0)
    assert _holding(ch_client, ns, texts[0]) == dict.fromkeys(_RECORD_TABLES, 0)
    # The second record reads as written.
    rows = _ok(
        control_plane_url,
        token,
        "memory.record.history",
        {"org": ORG, "namespace": ns, "record_id": second},
    )["rows"]
    assert rows and rows[0]["record"][field] == texts[1] and rows[0]["status"] == "active"

    again = _ok(control_plane_url, token, "memory.redact", redact)
    assert again["redacted"] is True and again["records_deleted"] == 0, again
