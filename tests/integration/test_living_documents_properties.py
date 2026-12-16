"""Frontmatter properties are served and filterable: `knowledge.get` and each
`knowledge.list` row answer them, a write names the values it left out in
`properties_skipped` and is never refused over them, and `property_equals` keeps the
documents whose current parse record holds every pair, reading no document text, also
after a tag write that records no parse."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("kprops")


def _ns() -> str:
    return f"kp-{uuid.uuid4().hex[:8]}"


def _adr(status: str, owner: str = "payments") -> str:
    return f"---\nstatus: {status}\nowner: {owner}\nreviewers: [ada]\n---\n# ADR\n\nWhy.\n"


def _columns(ch_client: Any, request_id: str, sql: str = "") -> list[str]:
    """Every column the statements of the `knowledge.list` call `request_id` read, of
    those whose text holds `sql`."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT arrayJoin(columns) FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {tag:String}) AND position(query, {sql:String}) > 0",
        parameters={"tag": f"knowledge.list {request_id}", "sql": sql},
    ).result_rows
    return [str(column) for (column,) in rows]


@pytest.mark.asyncio
async def test_property_equals_reads_no_text(control_plane_url: str, ch_client: Any) -> None:
    from loom import Agent

    ns = _ns()
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.call("knowledge.add", {"source_uri": "adr/7", "content": _adr("accepted")})
        await a.call("knowledge.add", {"source_uri": "adr/8", "content": _adr("proposed")})
        await a.call(
            "knowledge.add", {"source_uri": "adr/9", "content": _adr("accepted", "search")}
        )
        await a.call("knowledge.add", {"source_uri": "notes", "content": "# Notes\n"})
        listed = await a.call_with_meta(
            "knowledge.list", {"property_equals": {"status": "accepted", "owner": "payments"}}
        )
        one = await a.call("knowledge.list", {"property_equals": {"status": "accepted"}})
    assert [r["source_uri"] for r in listed.data["rows"]] == ["adr/7"]
    assert sorted(r["source_uri"] for r in one["rows"]) == ["adr/7", "adr/9"]
    # The filter is a term of the list statement, and no statement reads the text.
    filtered = _columns(ch_client, listed.request_id, "mapContains")
    assert "loom.document_parses.properties" in filtered
    assert "loom.documents.content" not in _columns(ch_client, listed.request_id)


@pytest.mark.asyncio
async def test_properties_served_and_skipped(control_plane_url: str) -> None:
    from loom import Agent

    ns = _ns()
    text = "---\nstatus: accepted\ndecided: 2026-03-02\nfinal: true\nweight: 1.5\n---\n# A\n"
    entries = [{"source_uri": "bulk", "content": _adr("draft")}]
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        added = await a.call("knowledge.add", {"source_uri": "adr/1", "content": _adr("x")})
        upserted = await a.call("knowledge.upsert", {"source_uri": "adr/2", "content": text})
        bulk = await a.call("knowledge.bulk_add", {"entries": entries})
        got = await a.call("knowledge.get", {"source_uri": "adr/2"})
        rows = {
            r["source_uri"]: r
            for r in (await a.call("knowledge.list", {"fields": ["title"]}))["rows"]
        }
    assert added["properties_skipped"] == ["reviewers: not a single value"]
    assert upserted["properties_skipped"] == []
    assert bulk["outcomes"][0]["properties_skipped"] == ["reviewers: not a single value"]
    served = {"status": "accepted", "decided": "2026-03-02", "final": "true", "weight": "1.5"}
    assert got["properties"] == served
    assert rows["adr/2"]["properties"] == served
    assert rows["adr/1"]["properties"] == {"status": "x", "owner": "payments"}
    assert rows["bulk"]["properties"] == {"status": "draft", "owner": "payments"}


@pytest.mark.asyncio
async def test_no_write_refused_over_properties(control_plane_url: str) -> None:
    from loom import Agent

    ns = _ns()
    many = "".join(f"k{i}: v\n" for i in range(34))
    text = f"---\n{many}long: {'x' * 300}\nmap: {{a: 1}}\nnothing:\n---\n# Many\n"
    refused = "---\na: &x 1\nb: *x\n---\n# Alias\n"  # the YAML loader refuses an alias
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        out = await a.call("knowledge.add", {"source_uri": "many", "content": text})
        alias = await a.call("knowledge.add", {"source_uri": "alias", "content": refused})
        got = await a.call("knowledge.get", {"source_uri": "many"})
        bad = await a.call("knowledge.get", {"source_uri": "alias"})
    assert out["written"] and alias["written"]
    assert got["content"] == text
    assert got["properties"] == {f"k{i}": "v" for i in range(32)}
    assert out["properties_skipped"] == [
        "k32: more than 32 properties",
        "k33: more than 32 properties",
        "long: value over 256 characters",
        "map: not a single value",
        "nothing: not a single value",
    ]
    assert (bad["content"], bad["properties"]) == (refused, {})


@pytest.mark.asyncio
async def test_property_filter_survives_a_tag_change(control_plane_url: str) -> None:
    from loom import Agent

    ns = _ns()
    wanted = {"property_equals": {"status": "accepted"}}
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.call("knowledge.add", {"source_uri": "adr/7", "content": _adr("accepted")})
        before = await a.call("knowledge.list", wanted)
        await a.call("knowledge.update_metadata", {"source_uri": "adr/7", "tags": ["team:pay"]})
        after = await a.call("knowledge.list", wanted)
        await a.call("knowledge.upsert", {"source_uri": "adr/7", "content": _adr("superseded")})
        changed = await a.call("knowledge.list", wanted)
    assert [r["source_uri"] for r in before["rows"]] == ["adr/7"]
    (row,) = after["rows"]
    assert row["tags"] == ["team:pay"]
    assert row["properties"] == {"status": "accepted", "owner": "payments"}
    assert changed["rows"] == []
