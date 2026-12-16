"""memory.redact of a decision's historical version deletes the typed record written
with it, through the wire and against the stored rows.

`decision.record` writes the version's row and a record of the same fields. After the
redaction no record table holds a row of that record, the records of the other versions
read as written, the version row stays as the redacted marker, another namespace's
record of the same key is untouched, and a repeat deletes nothing. When the row was
revised without a new record, the key's active record goes with the version it was
written with.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from tests.integration._resources import unique_org

ORG = unique_org("redact-records")
AGENT = "decider"
SCENARIO = "which store holds the session index"
_OUTCOMES = ("a single table", "one table per tenant", "a table per month")
# Where each record table names a record.
_RECORD_TABLES = {
    "loom.memory_records": "record_id = {rid:UUID}",
    "loom.memory_record_versions": "record_id = {rid:UUID}",
    "loom.memory_record_fields": "record_id = {rid:UUID}",
    "loom.memory_record_conflicts": (
        "(prior_record_id = {rid:UUID} OR incoming_record_id = {rid:UUID})"
    ),
}


def _call(base: str, token: str, op: str, payload: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=60.0) as c:
        return c.post(f"/v1/{op}", json=payload, headers={"Authorization": f"Bearer {token}"})


def _ok(base: str, token: str, op: str, payload: dict[str, Any]) -> dict[str, Any]:
    r = _call(base, token, op, payload)
    assert r.status_code == 200, (op, r.status_code, r.text)
    body: dict[str, Any] = r.json()
    return body


def _fields(outcome: str) -> dict[str, Any]:
    return {
        "category": "storage",
        "scenario": SCENARIO,
        "reasoning": f"{outcome} fits the read path",
        "outcome": outcome,
        "alternatives": [f"anything but {outcome}"],
    }


def _record(base: str, token: str, ns: str, outcome: str) -> dict[str, Any]:
    return _ok(
        base,
        token,
        "decision.record",
        {"org": ORG, "namespace": ns, "agent": AGENT, **_fields(outcome)},
    )


def _history(base: str, token: str, ns: str, key: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = _ok(
        base,
        token,
        "memory.history",
        {"org": ORG, "namespace": ns, "agent": AGENT, "memory_key": key},
    )["rows"]
    return rows


def _record_history(base: str, token: str, ns: str, record_id: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = _ok(
        base, token, "memory.record.history", {"org": ORG, "namespace": ns, "record_id": record_id}
    )["rows"]
    return rows


def _stored_rows(ch: Any, record_id: str) -> dict[str, int]:
    """The rows each record table holds of `record_id`, read without FINAL: a deleted
    row is in no part's result."""
    counts = {}
    for table, names in _RECORD_TABLES.items():
        result = ch.query(
            f"SELECT count() FROM {table} WHERE org = {{org:String}} AND {names}",
            parameters={"org": ORG, "rid": record_id},
        )
        counts[table] = int(result.result_rows[0][0])
    return counts


def _version_stating(history: list[dict[str, Any]], outcome: str) -> dict[str, Any]:
    """The oldest version whose statement holds `outcome`: the one its write stamped."""
    stating = [v for v in history if outcome in str(v["value"])]
    assert stating, (outcome, history)
    return min(stating, key=lambda v: int(v["version"]))


def test_a_redaction_deletes_the_record_of_the_redacted_version_only(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    ns, other = f"records-{uuid.uuid4().hex[:8]}", f"records-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns, other], roles=["admin"])
    written = [_record(control_plane_url, token, ns, outcome) for outcome in _OUTCOMES]
    key = written[0]["memory_key"]
    assert {w["memory_key"] for w in written} == {key}
    first, middle, last = (w["record_id"] for w in written)
    # The same decision in a second namespace: the same key, another tenant scope.
    elsewhere = _record(control_plane_url, token, other, _OUTCOMES[1])
    assert elsewhere["memory_key"] == key
    before = {rid: _stored_rows(ch_client, rid) for rid in (first, middle, last)}
    served = {rid: _record_history(control_plane_url, token, ns, rid) for rid in (first, last)}
    # The middle record is in every table: each re-decision recorded a conflict with it.
    assert all(n > 0 for n in before[middle].values()), before[middle]

    history = _history(control_plane_url, token, ns, key)
    target = _version_stating(history, _OUTCOMES[1])
    redact = {
        "org": ORG,
        "memory_id": target["memory_id"],
        "version": target["version"],
        "reason": "names a person",
        "redacted_by": "test",
    }
    out = _ok(control_plane_url, token, "memory.redact", redact)
    assert out["redacted"] is True and out["records_deleted"] == 1, out

    # The middle record is served by no read and stored in no table.
    assert _record_history(control_plane_url, token, ns, middle) == []
    assert _stored_rows(ch_client, middle) == dict.fromkeys(_RECORD_TABLES, 0)
    # The other two read as they did before the redaction, every field as written, and
    # keep every row but the conflicts that named the middle record.
    for record_id, outcome in ((first, _OUTCOMES[0]), (last, _OUTCOMES[2])):
        rows = _record_history(control_plane_url, token, ns, record_id)
        assert rows and rows == served[record_id], record_id
        fields = _fields(outcome)
        fields["alternatives"] = "\n".join(fields["alternatives"])
        for row in rows:
            assert {name: row["record"].get(name) for name in fields} == fields, row
        after = _stored_rows(ch_client, record_id)
        for table in (
            "loom.memory_records",
            "loom.memory_record_versions",
            "loom.memory_record_fields",
        ):
            assert after[table] == before[record_id][table], (table, record_id)
        assert after["loom.memory_record_conflicts"] == 0
    assert [r["status"] for r in _record_history(control_plane_url, token, ns, last)][0] == "active"

    # The version row stays as the marker, without its text.
    marked = {int(v["version"]): v for v in _history(control_plane_url, token, ns, key)}
    scrubbed = marked[int(target["version"])]
    assert scrubbed["redacted_at"] and _OUTCOMES[1] not in str(scrubbed["value"])
    assert _OUTCOMES[2] in str(max(marked.items())[1]["value"])

    # The second namespace keeps its record of the key, and reads none of this one's.
    assert _record_history(control_plane_url, token, other, elsewhere["record_id"])
    assert all(
        n > 0
        for t, n in _stored_rows(ch_client, elsewhere["record_id"]).items()
        if "conflicts" not in t
    )
    assert _record_history(control_plane_url, token, other, first) == []
    assert _record_history(control_plane_url, token, other, middle) == []

    # A repeat reaches the same version and finds no record.
    again = _ok(control_plane_url, token, "memory.redact", redact)
    assert again["redacted"] is True and again["records_deleted"] == 0, again
    assert _record_history(control_plane_url, token, ns, first)


def test_redacting_the_version_a_revised_row_was_recorded_with_deletes_its_active_record(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    ns = f"records-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    written = _record(control_plane_url, token, ns, _OUTCOMES[0])
    key, record_id = written["memory_key"], written["record_id"]
    recorded = _version_stating(_history(control_plane_url, token, ns, key), _OUTCOMES[0])
    # The row is revised without a new record: the active record is the first version's.
    _ok(
        control_plane_url,
        token,
        "memory.update_by_id",
        {"org": ORG, "memory_id": recorded["memory_id"], "value": "the index moved to a view"},
    )
    assert [r["status"] for r in _record_history(control_plane_url, token, ns, record_id)] == [
        "active"
    ]

    out = _ok(
        control_plane_url,
        token,
        "memory.redact",
        {"org": ORG, "memory_id": recorded["memory_id"], "version": recorded["version"]},
    )
    assert out["redacted"] is True and out["records_deleted"] == 1, out

    assert _record_history(control_plane_url, token, ns, record_id) == []
    assert _stored_rows(ch_client, record_id) == dict.fromkeys(_RECORD_TABLES, 0)
    # The decision reads answer as for a row without a record; the revised row is live.
    chain = _ok(
        control_plane_url, token, "decision.chain", {"org": ORG, "namespace": ns, "memory_key": key}
    )
    assert chain["seed_decision"] is None
    outcome = _call(
        control_plane_url,
        token,
        "decision.outcome",
        {"org": ORG, "namespace": ns, "memory_key": key, "realized_outcome": "it held"},
    )
    assert outcome.status_code == 404, outcome.text
    head = _ok(
        control_plane_url,
        token,
        "memory.get",
        {"org": ORG, "namespace": ns, "agent": AGENT, "memory_key": key},
    )
    assert "the index moved to a view" in str(head)
