"""`erasure.export` of a `namespace_list` scope reads each namespace the list names, in
every section, as the erasure of the same list erases them; a list it cannot read, or
one past `NAMESPACE_LIST_MAX`, is refused before anything is read."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pydantic import ValidationError

from server.auth.context import set_current_auth
from server.core import pg
from server.erasure.api.erasure import NAMESPACE_LIST_MAX, ErasureExportInput
from server.erasure.app import handlers as h
from server.erasure.store import exports as store_exports
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

ORG = "acme"
NAMES = ["pat-team", "rae-team"]
# The two forms a list is sent in, as `erasure.request` takes them.
FORMS = [json.dumps(NAMES), json.dumps({"namespaces": NAMES})]


class _Recording:
    """A ClickHouse client that answers no row and keeps each statement it is sent."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_k: Any) -> list:
        self.sent.append((sql, dict(params or {})))
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_value", FORMS)
async def test_every_section_of_a_list_export_reads_each_named_namespace(
    monkeypatch, scope_value
) -> None:
    """Each of the six sections binds the list's names and never the list's JSON as one
    namespace's name, the audit section by namespace tag as a namespace export reads it.
    Fails when a section compares `namespace` with the JSON text, or substring-scans the
    audit subjects for it."""
    ch = _Recording()
    monkeypatch.setattr(store_exports, "_default_client", lambda: ch)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    recorded: list[dict[str, Any]] = []

    async def _emit(**kw: Any) -> str:
        recorded.append(kw)
        return "h"

    monkeypatch.setattr(h.audit, "emit", _emit)
    set_current_auth(None)
    out = await h.handle_erasure_export(
        ErasureExportInput(
            org=ORG, scope_type="namespace_list", scope_value=scope_value, requester="ops@x"
        )
    )
    assert out.scope_value == scope_value
    tables = [
        "loom.memory",
        "loom.chunks",
        "loom.conversations",
        "loom.conversation_threads",
        "agent_events",
        "loom.audit_log",
    ]
    assert len(ch.sent) == len(tables)
    for (sql, params), table in zip(ch.sent, tables, strict=True):
        assert table in sql, sql
        assert "namespace IN {scope_names:Array(String)}" in sql, table
        assert params["scope_names"] == NAMES, table
        assert scope_value not in params.values(), table
    # The record keeps the names the export read, which the audit filter reads.
    [record] = recorded
    assert record["event_type"] == "erasure.exported" and record["namespace"] == "-"
    assert json.loads(record["subject"]["scope_value"]) == {"namespaces": NAMES}


async def _exported_record(monkeypatch, scope_value: str) -> dict[str, Any]:
    """The `erasure.exported` row an org-wide export of `scope_value` emits."""
    monkeypatch.setattr(store_exports, "_default_client", lambda: _Recording())
    monkeypatch.setattr(pg, "enabled", lambda: False)
    recorded: list[dict[str, Any]] = []

    async def _emit(**kw: Any) -> str:
        recorded.append(kw)
        return "h"

    monkeypatch.setattr(h.audit, "emit", _emit)
    set_current_auth(None)
    await h.handle_erasure_export(
        ErasureExportInput(
            org=ORG, scope_type="namespace_list", scope_value=scope_value, requester="ops@x"
        )
    )
    [record] = recorded
    return record


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope_value",
    [
        '[" vault", "team"]',
        '["\u00a0vault", "team"]',
        # Python keeps a repeated key's last value, ClickHouse's JSON functions the first.
        '{"namespaces": ["team"], "namespaces": ["vault"]}',
    ],
    ids=["space", "nbsp", "repeated-key"],
)
async def test_a_list_exports_record_is_hidden_from_a_reader_the_list_hides_a_name_from(
    monkeypatch, scope_value
) -> None:
    """The export reads `vault` for each spelling, so its record, which carries the counts
    it read there, shows to no reader from whom an org-wide read hides `vault`, and to one
    from whom only another name is hidden. Fails when the record keeps the list as sent,
    which ClickHouse reads as ` vault` or `team`."""
    from server.observability.store.erasure_audit import erasure_rows_shown

    record = await _exported_record(monkeypatch, scope_value)
    insert = (
        "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject, request_id)"
        " VALUES ({event:String}, {org:String}, {ns:String}, 'ops', {subject:String}, 'x')"
    )
    row = {
        "event": record["event_type"],
        "org": ORG,
        "ns": record["namespace"],
        "subject": json.dumps(record["subject"]),
    }

    def shown(hidden: list[str]) -> int:
        term, params = erasure_rows_shown(ORG, hidden, None)
        sql = f"SELECT count() AS n FROM loom.audit_log WHERE org = {{org:String}}{term}"
        return int(run([ddl("audit_log"), insert], sql, {**row, **params})[0]["n"])

    assert shown(["vault"]) == 0
    assert shown(["other"]) == 1


@pytest.mark.parametrize(
    "scope_value",
    [
        "pat-team",  # one name, not a list
        "[]",
        '{"namespaces": "pat-team"}',
        json.dumps([f"n{i}" for i in range(NAMESPACE_LIST_MAX + 1)]),
    ],
)
def test_a_list_export_refuses_a_list_it_cannot_read(scope_value) -> None:
    with pytest.raises(ValidationError, match="namespace_list scope_value"):
        ErasureExportInput(
            org=ORG, scope_type="namespace_list", scope_value=scope_value, requester="ops@x"
        )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("scope_value", FORMS)
def test_a_list_export_reads_the_memories_of_each_namespace_it_names(scope_value) -> None:
    """Run on clickhouse-local: the memory rows of both named namespaces, and none of a
    third's."""

    class _Local:
        async def query_all(self, sql, params=None, **_k):
            values = ", ".join(
                f"('{ORG}', '{ns}', 'a', '-', '-', 'k', '\"v\"', 1)"
                for ns in (*NAMES, "other-team")
            )
            insert = (
                "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id,"
                f" memory_key, value, version) VALUES {values}"
            )
            return run([ddl("memory"), insert], sql, params)

    got = asyncio.run(
        store_exports.export_memory(
            ORG, "namespace_list", scope_value, include_tombstoned=True, limit=10, ch=_Local()
        )
    )
    assert [r["namespace"] for r in got] == NAMES


def test_under_postgres_a_list_export_reads_the_heads_of_each_named_namespace(
    monkeypatch,
) -> None:
    """The memory section under the Postgres authority binds the names as one array, less
    a name Postgres cannot store; a list of only such names sends nothing."""
    seen: list[tuple[str, tuple[object, ...]]] = []

    async def _fetch(sql, *args):
        seen.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", _fetch)
    asyncio.run(
        store_exports.export_memory_heads(
            ORG,
            "namespace_list",
            json.dumps([*NAMES, "bad\x00"]),
            include_tombstoned=True,
            limit=5,
        )
    )
    [(sql, args)] = seen
    assert "namespace = ANY($2::text[])" in sql and args[:3] == (ORG, NAMES, 5)
    assert (
        asyncio.run(
            store_exports.export_memory_heads(
                ORG, "namespace_list", json.dumps(["bad\x00"]), include_tombstoned=True, limit=5
            )
        )
        == []
    )
    assert len(seen) == 1
