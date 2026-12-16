"""`knowledge.bulk_add` with `replace` against a real store: a reload retires the earlier
version at each address, skips the entries whose document is unchanged, and concurrent
loads of one batch leave one live version per address."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.knowledge.domain.live_chunks import live_chunk_sql  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("kreload")
LINK = "https://pages.example.com/handbook"


def _live_chunks(ch_client: Any, ns: str) -> dict[str, dict[int, list[str]]]:
    """Each address's live chunk text by the version that wrote it."""
    rows = ch_client.query(
        "SELECT source_uri, doc_version, content FROM loom.chunks"
        " WHERE org = {org:String} AND namespace = {ns:String} AND "
        + live_chunk_sql(namespace="ns"),
        parameters={"org": ORG, "ns": ns},
    ).result_rows
    live: dict[str, dict[int, list[str]]] = {}
    for uri, version, content in rows:
        live.setdefault(str(uri), {}).setdefault(int(version), []).append(str(content))
    return live


def _documents(ch_client: Any, ns: str) -> dict[str, tuple[int, str, str, str]]:
    """Each live document's version, title, text and source class."""
    rows = ch_client.query(
        "SELECT source_uri, version, title, content, toString(source_class)"
        " FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL",
        parameters={"org": ORG, "ns": ns},
    ).result_rows
    return {str(r[0]): (int(r[1]), str(r[2]), str(r[3]), str(r[4])) for r in rows}


@pytest.mark.asyncio
async def test_a_reload_replaces_changed_entries_and_skips_the_rest(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when a reload leaves an earlier version of a changed entry searchable,
    writes an entry whose document is unchanged, or loses a field of a written one."""
    from loom import Agent

    ns = f"kr-{uuid.uuid4().hex[:6]}"
    uris = [f"doc://{ns}/{name}" for name in ("kept", "retitled", "rewritten")]
    first = [
        {
            "source_uri": uri,
            "content": f"the first text of {uri}",
            "title": "Handbook",
            "tags": ["handbook"],
            "metadata": {"team": "db"},
            "source_link": LINK,
        }
        for uri in uris
    ]
    second = [
        first[0],
        {**first[1], "title": "Handbook, second edition"},
        {**first[2], "content": "the second text, about merge trees"},
    ]
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        loaded = await a.knowledge.bulk_add(first, replace=True, source_class="imported")
        assert [w["source_uri"] for w in loaded["written"]] == uris
        assert loaded["unchanged"] == []
        before = _documents(ch_client, ns)

        reloaded = await a.knowledge.bulk_add(second, replace=True, source_class="imported")
        assert [w["source_uri"] for w in reloaded["written"]] == uris[1:]
        assert reloaded["unchanged"] == uris[:1]

        after = _documents(ch_client, ns)
        assert after[uris[0]] == before[uris[0]]  # no new row for the unchanged entry
        assert after[uris[1]][1:] == ("Handbook, second edition", first[1]["content"], "imported")
        assert after[uris[2]][1:] == ("Handbook", second[2]["content"], "imported")
        live = _live_chunks(ch_client, ns)
        assert {uri: set(versions) for uri, versions in live.items()} == {
            uri: {after[uri][0]} for uri in uris
        }
        assert live[uris[2]][after[uris[2]][0]] == [second[2]["content"]]

        got = await a.knowledge.get(uris[2])
        assert got is not None
        assert (got["content"], got["tags"]) == (second[2]["content"], ["handbook"])
        assert got["metadata"] == {"team": "db", "source_link": LINK}
        hits = await a.knowledge.search("the first text", top_k=10, namespace_scope="this")
        assert first[2]["content"] not in {h.content for h in hits}

        # Every entry unchanged: nothing is written and each address is named.
        again = await a.knowledge.bulk_add(second, replace=True, source_class="imported")
        assert again["written"] == [] and again["unchanged"] == uris
        assert _documents(ch_client, ns) == after
        assert _live_chunks(ch_client, ns) == live


@pytest.mark.asyncio
async def test_a_load_without_the_flag_keeps_the_earlier_version(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when a bulk add without the flag skips an entry or names one unchanged. A
    reload with the flag then leaves one live version, whichever versions the earlier
    loads left."""
    from loom import Agent

    ns = f"kr-{uuid.uuid4().hex[:6]}"
    entries = [{"source_uri": f"doc://{ns}/a", "content": "a body that stays the same"}]
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.bulk_add(entries)
        repeated = await a.knowledge.bulk_add(entries)
        assert len(repeated["written"]) == 1 and repeated["unchanged"] == []

        reloaded = await a.knowledge.bulk_add(entries, replace=True)
    version = _documents(ch_client, ns)[entries[0]["source_uri"]][0]
    assert set(_live_chunks(ch_client, ns)[entries[0]["source_uri"]]) == {version}
    assert len(reloaded["written"]) + len(reloaded["unchanged"]) == 1


@pytest.mark.asyncio
async def test_eight_loaders_of_one_batch_leave_one_live_version_per_address(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when concurrent loads of one batch leave an address with two live versions,
    with chunks of a version other than its document's, or with no chunks at all."""
    from loom import Agent

    ns = f"kr-{uuid.uuid4().hex[:6]}"
    entries = [
        {"source_uri": f"doc://{ns}/{i}", "content": f"page {i} of the corpus", "title": f"p{i}"}
        for i in range(12)
    ]
    uris = [e["source_uri"] for e in entries]
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        answers = await asyncio.gather(
            *(a.knowledge.bulk_add(entries, replace=True) for _ in range(8))
        )
    for answer in answers:
        named = [w["source_uri"] for w in answer["written"]] + answer["unchanged"]
        assert sorted(named) == sorted(uris)
    documents = _documents(ch_client, ns)
    live = _live_chunks(ch_client, ns)
    assert sorted(documents) == sorted(uris)
    for entry in entries:
        uri = entry["source_uri"]
        assert live[uri] == {documents[uri][0]: [entry["content"]]}
