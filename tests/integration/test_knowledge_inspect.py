"""knowledge.inspect against a live Loom + ClickHouse.

A namespace holds a guide revised once (knowledge.upsert twice), a notes page written
twice with knowledge.add, a page on a web URI, a deleted document, and a document whose
chunks are under another embedding model; one chunk of the guide carries no vector.
The second add of the notes page replaces the first: a search returns the second
version's passage alone and the report finds no document with two live versions. The
first version is then made live again, as an add of a build one release behind leaves
it. No wire op writes that state or the last two, so their rows go in through ClickHouse. Three
decided rows cite the guide's sections, one pinned and one tagged source-changed, and a
proposed one cites it too. The report counts each, cites namespace.audit, and writes
nothing.

A second namespace follows its postings through `loom lexical-postings-reset`: the
report's postings section says `none` before the worker's first check, `complete` after
it, names the reset once the command asked for it, and reads `complete` again with every
chunk's postings once the worker deleted and refilled them. The worker's passes run in
this process, since the server under test runs none.

A third namespace is searched: once its postings are `complete` the report lists no
finding and the server ranks a lexical search of it from the postings, and once a reset
has marked it `filling` the server ranks the same search from the chunks' text and
returns the same hit. How the server ranked is read from the statements it sent for the
request.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.ch import CHClient  # noqa: E402
from server.core.vectors.index.domain import STATE_CACHE_SECONDS  # noqa: E402
from server.knowledge.app.document_checks import _not_checked  # noqa: E402
from server.knowledge.domain import chunk_terms as terms  # noqa: E402
from server.knowledge.store import chunk_terms as terms_store  # noqa: E402
from server.knowledge.workers import chunk_terms as terms_worker  # noqa: E402
from tests.integration._resources import (  # noqa: E402
    memory_rows,
    past_rate_limit,
    unique_org,
)
from tests.integration.test_chunk_terms_ch import ch  # noqa: E402, F401 — the fixture
from tests.integration.test_chunk_terms_worker_ch import NO_OLDER_BUILD, _Later  # noqa: E402
from tests.integration.test_lexical_postings_ch import _kinds, _tagged  # noqa: E402

ORG = unique_org("kinspect")


def _retire_chunks(ch_client: Any, ns: str, uri: str) -> None:
    """Retires every chunk version `uri` holds. No wire op leaves a live document
    without a live chunk, so the rows go in through ClickHouse."""
    ch_client.command(
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, "
        "source_uri, doc_version, superseded_at) SELECT DISTINCT org, namespace, "
        "embedding_model, source_uri, doc_version, now() FROM loom.chunks "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": ORG, "ns": ns, "uri": uri},
    )


def _extra_chunk(ch_client: Any, ns: str, uri: str, *, model: str, idx: int, dim: int) -> None:
    """One more chunk at `uri`'s newest version, copied from a chunk of it: under `model`
    (the copied chunk's when empty), with `dim` as its vector's length (0 for no vector)."""
    ch_client.command(
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
        "doc_version, embedding_model, embedding_dim, embedding) "
        "SELECT org, namespace, source_uri, {idx:UInt32}, 'extra chunk', doc_version, "
        "if({model:String} = '', embedding_model, {model:String}), {dim:UInt16}, "
        "embedding FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_uri = {uri:String} ORDER BY doc_version DESC LIMIT 1",
        parameters={"org": ORG, "ns": ns, "uri": uri, "model": model, "idx": idx, "dim": dim},
    )


@pytest.mark.asyncio
async def test_inspect_reports_formats_revisions_chunks_and_decisions(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    ns = f"ki-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="writer")
    viewer = mint_test_token(org=ORG, namespaces=[ns], roles=["viewer"], subject="viewer")
    base = {"org": ORG, "namespace": ns}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:

        async def post(op: str, body: dict[str, Any], token: str = writer) -> dict[str, Any]:
            r = await c.post(
                f"/v1/{op}", json={**base, **body}, headers={"Authorization": f"Bearer {token}"}
            )
            assert r.status_code == 200, (op, r.text[:400])
            return r.json()

        guide = "docs/guide.md"
        await post("knowledge.upsert", {"source_uri": guide, "content": "# Intro\nOld text."})
        await post(
            "knowledge.upsert",
            {"source_uri": guide, "title": "Guide", "content": "# Intro\nWe ship weekly."},
        )

        def notes_retired() -> int:
            """The versions of the notes page that are retired."""
            return int(
                ch_client.command(
                    "SELECT uniqExact(doc_version) FROM loom.chunk_supersessions "
                    "WHERE org = {org:String} AND namespace = {ns:String} "
                    "AND source_uri = 'docs/notes.md'",
                    parameters={"org": ORG, "ns": ns},
                )
            )

        await post("knowledge.add", {"source_uri": "docs/notes.md", "content": "First."})
        assert notes_retired() == 0  # an add at a new address retires nothing
        await post("knowledge.add", {"source_uri": "docs/notes.md", "content": "Second."})
        # The add again replaced the document, under either authority: its first
        # version is retired, every mode of a search returns the second alone, and the
        # report finds no document with two live versions.
        assert notes_retired() == 1
        for mode in ("lexical", "semantic", "hybrid"):
            found = await post(
                "knowledge.search",
                {"query": "First. Second.", "search_mode": mode, "namespace_scope": "this"},
                viewer,
            )
            notes = [h["content"] for h in found["results"] if h["source_uri"] == "docs/notes.md"]
            assert notes == ["Second."], (mode, found["results"])
            assert found["stale_dropped"] == 0, mode
        replaced = await post("knowledge.inspect", {"sample_limit": 3}, viewer)
        mixed = next(f for f in replaced["findings"] if f["code"] == "mixed_live_versions")
        assert (mixed["count"], mixed["samples"]) == (0, [])
        # Two live versions are what an add of a build one release behind leaves
        # (rolling upgrades, rule 39): the first version's retirement is taken back.
        ch_client.command(
            "DELETE FROM loom.chunk_supersessions WHERE org = {org:String} AND "
            "namespace = {ns:String} AND source_uri = 'docs/notes.md' "
            "SETTINGS lightweight_deletes_sync = 2",
            parameters={"org": ORG, "ns": ns},
        )
        await post(
            "knowledge.add",
            {"source_uri": "https://wiki.example/pages/plan.html?v=2", "content": "Plan."},
        )
        await post("knowledge.add", {"source_uri": "docs/gone.md", "content": "Gone."})
        await post("knowledge.delete", {"source_uri": "docs/gone.md"})
        await post("knowledge.add", {"source_uri": "docs/old.md", "content": "Old model."})

        # docs/old.md's chunks retired and written again under a model this server does not
        # embed with; one more chunk of the guide's live version with no vector.
        _retire_chunks(ch_client, ns, "docs/old.md")
        _extra_chunk(ch_client, ns, "docs/old.md", model="retired-model", idx=0, dim=3072)
        _extra_chunk(ch_client, ns, guide, model="", idx=9, dim=0)

        # A document as knowledge.ingest publishes it (the extractor service and the ingest
        # worker do not run here): revision 2 with its format, parser and ingestion, one
        # chunk with keys at its version, and a later attempt's chunks that never
        # published, retired as the job's failure retires them.
        sheet, job = "files/sheet.xlsx", str(uuid.uuid4())
        ch_client.command(
            "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version, "
            "revision, format, blob_content_type, original_filename, parser, artifact_sha256, "
            "ingestion_id) VALUES ({org:String}, {ns:String}, {uri:String}, 'Sheet', 'cells', "
            "1001, 2, 'xlsx', 'application/vnd.ms-excel', 'sheet.xlsx', 'ref/1', "
            "repeat('a', 64), {job:String})",
            parameters={"org": ORG, "ns": ns, "uri": sheet, "job": job},
        )
        for version in (1001, 1002):
            ch_client.command(
                "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
                "doc_version, embedding_model, embedding_dim, embedding, keys) "
                "SELECT org, namespace, {uri:String}, 0, 'Sheet1 cells', {v:UInt64}, "
                "embedding_model, embedding_dim, embedding, ['Sheet1'] FROM loom.chunks "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND source_uri = 'docs/notes.md' LIMIT 1",
                parameters={"org": ORG, "ns": ns, "uri": sheet, "v": version},
            )
        ch_client.command(
            "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, "
            "source_uri, doc_version, superseded_at) SELECT DISTINCT org, namespace, "
            "embedding_model, source_uri, doc_version, now() FROM loom.chunks "
            "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
            "AND doc_version = 1002",
            parameters={"org": ORG, "ns": ns, "uri": sheet},
        )

        cite = f"knowledge:{ns}/{guide}#Intro"
        keys = []
        for n, tags in enumerate(([], ["source-changed"], [])):
            out = await post(
                "decision.record",
                {
                    "agent": "loom-decisions",
                    "category": "release",
                    "scenario": f"cadence {n}",
                    "reasoning": "We ship weekly.",
                    "outcome": "weekly",
                    "tags": tags,
                    "source_resource_id": cite,
                },
            )
            keys.append(out["memory_key"])
        await post(
            "decision.record",
            {
                "agent": "loom-decisions",
                "category": "release",
                "scenario": "move to daily releases",
                "reasoning": "Weekly is slow.",
                "outcome": "daily",
                "stage": "proposed",
                "source_resource_id": cite,
            },
        )
        row = await post("memory.get", {"agent": "loom-decisions", "memory_key": keys[2]})
        # memory.pin writes the row it is given: the row's type, tags and citation ride.
        await post(
            "memory.pin",
            {
                "agent": "loom-decisions",
                "memory_key": keys[2],
                "value": row["value"],
                "memory_type": "decision",
                "tags": row["tags"],
                "source_resource_id": cite,
            },
        )

        before = memory_rows(ch_client, ORG)
        out = await post("knowledge.inspect", {"sample_limit": 3}, viewer)

    # The sheet's row is written here, not by a publish, so it has no parse record: the
    # checks that read one count it as not checked. docs/old.md's live chunks are under
    # another model, which the near-duplicate check does not compare.
    unparsed = _not_checked(1)
    assert out["skipped"] == [
        f"anchor_invalid: {unparsed}",
        f"document_link_broken: {unparsed}",
        "near_duplicate_sections: 1 documents have chunks under another embedding model, "
        "which were not compared",
        f"document_over_budget: {unparsed}",
        f"section_over_budget: {unparsed}",
    ], out["skipped"]
    docs = out["documents"]
    # The sheet's unpublished attempt is a retired chunk version no revision numbers.
    assert (docs["live"], docs["deleted"], docs["retired_versions"]) == (5, 1, 4)
    # From the rows: the guide's, the notes' and the sheet's second revisions.
    assert (docs["earlier_revisions"], docs["unnumbered"]) == (3, 0)
    assert {f["name"]: (f["live"], f["deleted"]) for f in docs["by_format"]} == {
        ".md": (3, 1),
        ".html": (1, 0),
        "xlsx": (1, 0),  # the row's format, not its content type
    }
    assert {s["name"]: s["live"] for s in docs["by_source_scheme"]} == {"(none)": 4, "https": 1}

    chunks = out["chunks"]
    assert chunks["unembedded"] == 1 and chunks["live"] == chunks["searchable"] + 2
    assert {m["model"] for m in chunks["by_model"]} == {chunks["embedder_model"], "retired-model"}

    findings = {f["code"]: f for f in out["findings"]}
    assert findings["unembedded_chunks"]["samples"] == [guide]
    assert findings["chunks_under_other_model"]["samples"] == ["docs/old.md"]
    assert findings["mixed_live_versions"]["samples"] == ["docs/notes.md"]
    assert findings["documents_without_chunks"]["count"] == 0
    assert all(f["ingested"] == 0 for f in out["findings"])
    # The document check's findings are contract violations.
    assert {f["kind"] for f in out["findings"]} == {
        "system_state",
        "usage_heuristic",
        "contract_violation",
    }

    # Three of the five live documents, so the listing says it is not all of them.
    assert len(out["listed"]) == 3 and out["listed_complete"] is False
    # The namespace total counts the guide's decisions whether or not it is listed.
    decided = out["decisions"]["all_documents"]["decided"]
    proposed = out["decisions"]["all_documents"]["proposed"]
    counts = ("total", "confirmed", "pinned", "unconfirmed", "source_changed", "outcome_known")
    assert tuple(decided[k] for k in counts) == (3, 0, 1, 2, 1, 0)
    assert tuple(proposed[k] for k in counts) == (1, 0, 0, 1, 0, 0)
    assert [m["code"] for m in out["memory_findings"]] == ["oversized_values", "episodic_blobs"]

    # With room for every document, each carries its own chunks and decisions.
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        r = await c.post(
            "/v1/knowledge.inspect",
            json={**base, "sample_limit": 10},
            headers={"Authorization": f"Bearer {viewer}"},
        )
    assert r.json()["listed_complete"] is True
    listed = {d["source_uri"]: d for d in r.json()["listed"]}
    assert set(listed) == {
        guide,
        sheet,
        "docs/notes.md",
        "docs/old.md",
        "https://wiki.example/pages/plan.html?v=2",
    }
    x = listed[sheet]
    assert (x["format"], x["revision"], x["ingestion_id"], x["retired_versions"]) == (
        "xlsx",
        2,
        job,
        1,
    )
    assert (x["chunks"]["live"], x["chunks"]["searchable"], x["chunks"]["versions"]) == (1, 1, 1)
    assert listed["docs/notes.md"]["ingestion_id"] == ""
    g = listed[guide]
    assert (g["title"], g["retired_versions"], g["chunks"]["versions"]) == ("Guide", 1, 1)
    assert g["chunks"]["unembedded"] == 1 and g["chunks"]["searchable"] == 1
    assert tuple(g["decisions"]["decided"][k] for k in counts) == (3, 0, 1, 2, 1, 0)
    assert g["decisions"]["proposed"]["total"] == 1
    assert listed["docs/notes.md"]["chunks"]["versions"] == 2
    assert listed["docs/notes.md"]["decisions"]["decided"]["total"] == 0
    old = listed["docs/old.md"]
    assert (old["chunks"]["other_model"], old["chunks"]["searchable"]) == (1, 0)
    assert old["chunks"]["models"] == ["retired-model"] and old["retired_versions"] == 1
    assert listed["https://wiki.example/pages/plan.html?v=2"]["source_scheme"] == "https"

    assert memory_rows(ch_client, ORG) == before


@pytest.mark.asyncio
async def test_a_reindex_clears_each_chunk_finding_for_a_text_document(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The three chunk findings tell a reader that a metadata update with `reindex` set
    and nothing else repairs a text document. Three text documents, one with no live
    chunk, one with a live chunk that has no vector and one whose live chunks are under
    another model, are each counted by their finding, re-indexed by a writer, then
    counted by none and returned by a search. Fails when a re-index that changes nothing
    else stores nothing, when it leaves the chunk with no vector or the other model's
    chunks live, and when the document it rewrote is still not searchable."""
    ns = f"ki-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="writer")
    texts = {
        "docs/no-chunk.md": "Harbour pilots board every tanker at the outer buoy.",
        "docs/no-vector.md": "Greenhouse tomatoes ripen under sodium lamps in winter.",
        "docs/other-model.md": "Glacier surveys measure meltwater with radar each spring.",
    }
    no_chunk, no_vector, other_model = texts
    finding_of = {
        "documents_without_chunks": no_chunk,
        "unembedded_chunks": no_vector,
        "chunks_under_other_model": other_model,
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:

        async def post(op: str, body: dict[str, Any]) -> dict[str, Any]:
            r = await past_rate_limit(
                lambda: c.post(
                    f"/v1/{op}",
                    json={"org": ORG, "namespace": ns, **body},
                    headers={"Authorization": f"Bearer {writer}"},
                )
            )
            assert r.status_code == 200, (op, r.text[:400])
            return r.json()

        async def counted() -> dict[str, tuple[int, list[str]]]:
            """Each chunk finding's count and samples, as the report answers them."""
            out = await post("knowledge.inspect", {"sample_limit": 3})
            by_code = {f["code"]: f for f in out["findings"]}
            return {code: (by_code[code]["count"], by_code[code]["samples"]) for code in finding_of}

        async def found(uri: str) -> bool:
            """Whether a search for the document's own text returns it."""
            hits = await post("knowledge.search", {"query": texts[uri], "namespace_scope": "this"})
            return uri in [h["source_uri"] for h in hits["results"]]

        for uri, text in texts.items():
            await post("knowledge.add", {"source_uri": uri, "content": text})
        _retire_chunks(ch_client, ns, no_chunk)
        _extra_chunk(ch_client, ns, no_vector, model="", idx=9, dim=0)
        _retire_chunks(ch_client, ns, other_model)
        _extra_chunk(ch_client, ns, other_model, model="retired-model", idx=0, dim=3072)

        assert await counted() == {code: (1, [uri]) for code, uri in finding_of.items()}
        assert not await found(no_chunk) and not await found(other_model)

        for uri in texts:
            out = await post("knowledge.update_metadata", {"source_uri": uri, "reindex": True})
            assert (out["outcome"], out["revision"]) == ("updated", 2), (uri, out)

        assert await counted() == dict.fromkeys(finding_of, (0, []))
        for uri in texts:
            assert await found(uri), uri


@pytest.mark.asyncio
async def test_a_narrowed_token_reads_documents_but_no_audit_and_a_foreign_one_is_refused(
    control_plane_url: str, mint_test_token: Any
) -> None:
    from server.auth.jwt import mint_token

    ns = f"ki-{uuid.uuid4().hex[:6]}"
    body = {"org": ORG, "namespace": ns}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        anonymous = await c.post("/v1/knowledge.inspect", json=body)
        if anonymous.status_code == 200:
            pytest.skip("the server does not enforce auth")
        pinned = mint_token(
            subject="sa:kinspect-pinned",
            org=ORG,
            namespaces=[ns],
            roles=["viewer"],
            ttl_seconds=600,
            is_service_account=True,
            read_scope="own_user",
            read_user_id="u1",
        )
        r = await c.post(
            "/v1/knowledge.inspect", json=body, headers={"Authorization": f"Bearer {pinned}"}
        )
        assert r.status_code == 200, r.text[:300]
        assert r.json()["memory_findings"] == []
        assert any(s.startswith("memory_findings: ") for s in r.json()["skipped"])
        foreign = mint_test_token(org=ORG, namespaces=[f"{ns}-other"], roles=["viewer"])
        r = await c.post(
            "/v1/knowledge.inspect", json=body, headers={"Authorization": f"Bearer {foreign}"}
        )
        assert r.status_code == 403, r.text[:300]


# How long a worker pass may hold for another test's unfinished mutation of the postings.
_HELD_SECONDS = 120.0


async def _postings_pass(
    ch: CHClient,  # noqa: F811
    org: str,
    namespace: str,
    model: str,
    *,
    later_s: int = 0,
) -> str:
    """What one pass of the postings worker does for the namespace `later_s` seconds
    from now. A pass that holds is taken again until the deadline: it holds for an
    unfinished mutation of the postings table (a delete another test sent), which may
    end before a second read of the mutations would see it."""
    client = _Later(ch, later_s)
    deadline = asyncio.get_running_loop().time() + _HELD_SECONDS
    while True:
        state = await terms_store.state(org, namespace, model=model, ch=client)
        run = terms_worker.Pass(model=model, below_age_ms=NO_OLDER_BUILD)
        did = await terms_worker.advance(state, run, ch=client)
        if did != "held":
            return did
        assert asyncio.get_running_loop().time() < deadline, "the postings worker kept holding"
        await asyncio.sleep(0.25)


def _loom(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """`loom …` as an operator runs it against the store under test, with no sign-in."""
    return subprocess.run(
        [sys.executable, "-m", "server.cli", *args],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=240,
        check=False,
    )


@pytest.mark.asyncio
async def test_the_postings_block_follows_a_reset_and_a_refill(
    control_plane_url: str,
    mint_test_token: Any,
    ch_target_required: None,
    ch: CHClient,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Fails when the section reports another state than the worker wrote, counts
    other chunks than the namespace's searchable ones, shows a reset before the command
    asked for one or after the worker deleted for it, when the command deletes a posting
    itself, and when a viewer of another namespace reads the section."""
    org, ns = unique_org("kpostings"), f"kp-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="writer")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="viewer")
    base = {"org": org, "namespace": ns}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:

        async def post(op: str, body: dict[str, Any], token: str) -> httpx.Response:
            return await past_rate_limit(
                lambda: c.post(
                    f"/v1/{op}",
                    json={**base, **body},
                    headers={"Authorization": f"Bearer {token}"},
                )
            )

        async def report() -> dict[str, Any]:
            r = await post("knowledge.inspect", {"sample_limit": 0}, viewer)
            assert r.status_code == 200, r.text[:400]
            out = r.json()
            assert not [line for line in out["skipped"] if line.startswith("postings")]
            assert "lexical_ranks_from_text" in out["coverage"]["rules_run"]
            # A namespace of three documents is far below the finding's threshold.
            assert "lexical_ranks_from_text" not in {f["code"] for f in out["findings"]}
            return out

        # A namespace with no document: `none`, zero counts.
        empty = (await report())["postings"]
        unchecked = {
            "state": "none",
            "chunk_rows": 0,
            "rankable_chunks": 0,
            "checked_at": None,
            "filled_by_last_check": 0,
            "orphans_found_by_last_check": 0,
            "reset_requested_at": None,
        }
        assert empty == unchecked

        for name in ("guide", "notes", "plan"):
            r = await post(
                "knowledge.add",
                {"source_uri": f"docs/{name}.md", "content": f"The {name} says what ships."},
                writer,
            )
            assert r.status_code == 200, r.text[:400]
        first = await report()
        model, chunks = first["chunks"]["embedder_model"], first["chunks"]["searchable"]
        assert chunks >= 3
        # The view wrote each chunk's postings inside its insert; no check has run.
        assert first["postings"] == {**unchecked, "chunk_rows": chunks, "rankable_chunks": chunks}

        assert await _postings_pass(ch, org, ns, model) == "complete"
        checked = (await report())["postings"]
        assert checked["checked_at"] is not None
        assert checked == {
            **first["postings"],
            "state": "complete",
            "checked_at": checked["checked_at"],
        }

        # The command asks; it deletes nothing, and the section names the request.
        refused = _loom(tmp_path, "lexical-postings-reset", "--org", org)
        assert refused.returncode == 2 and "--namespace" in refused.stderr
        asked = _loom(tmp_path, "lexical-postings-reset", "--org", org, "--namespace", ns)
        assert asked.returncode == 0, asked.stderr[-400:]
        assert "nothing is deleted yet" in asked.stdout
        pending = (await report())["postings"]
        assert pending["reset_requested_at"] is not None
        assert pending == {**checked, "reset_requested_at": pending["reset_requested_at"]}

        status = _loom(tmp_path, "lexical-postings-status", "--org", org)
        assert status.returncode == 0, status.stderr[-400:]
        [line] = status.stdout.splitlines()
        assert line.startswith(f"{org}/{ns}  complete  {chunks} of {chunks} chunk(s) with postings")
        assert "  reset requested " in line

        # The worker marks the namespace filling, and deletes and refills a minute later.
        assert await _postings_pass(ch, org, ns, model) == "reset"
        marked = (await report())["postings"]
        # The reset's row holds no check's counts, so the section reports no check.
        assert marked == {
            **pending,
            "state": "filling",
            "checked_at": None,
            "filled_by_last_check": 0,
            "orphans_found_by_last_check": 0,
        }
        did = await _postings_pass(ch, org, ns, model, later_s=terms.RESET_HOLD_SECONDS)
        assert did == "filled"
        refilled = (await report())["postings"]
        assert (refilled["state"], refilled["reset_requested_at"]) == ("filling", None)
        assert (refilled["chunk_rows"], refilled["rankable_chunks"]) == (chunks, chunks)
        assert refilled["filled_by_last_check"] == chunks
        did = await _postings_pass(ch, org, ns, model, later_s=terms.COMPLETE_HOLD_SECONDS)
        assert did == "complete"
        again = (await report())["postings"]
        assert again == {**checked, "checked_at": again["checked_at"]}
        assert again["checked_at"] >= checked["checked_at"]

        # The section is read under the op's own authorization.
        foreign = mint_test_token(org=org, namespaces=[f"{ns}-other"], roles=["viewer"])
        r = await post("knowledge.inspect", {}, foreign)
        if (await c.post("/v1/knowledge.inspect", json=base)).status_code != 200:
            assert r.status_code == 403, r.text[:300]


# How long a search may follow the worker's row: the server keeps an org's state that
# long, and the margin covers one search and the read of its statements.
_STATE_KEPT_SECONDS = STATE_CACHE_SECONDS + 20.0


def _ranked_by(kinds: dict[str, list[dict[str, Any]]]) -> list[str]:
    """How the server ranked one lexical search, from the statements it sent: `postings`
    for a ranking over loom.chunk_terms and `text` for one over the chunks' text."""
    over_text = [s for s in kinds["rows"] if "lexical_bits" in s["query"]]
    return ["postings"] * len(kinds["ranking"]) + ["text"] * len(over_text)


@pytest.mark.asyncio
async def test_a_complete_namespace_is_searched_from_its_postings(
    control_plane_url: str,
    mint_test_token: Any,
    ch_target_required: None,
    ch: CHClient,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Fails when the report reads `complete` with no finding of a namespace the server
    ranks from text, when the server ranks a namespace the worker marked `filling` from
    its postings after the state it keeps has expired, and when the search ranked from
    text returns another hit, score or distance than the one ranked from postings."""
    org, ns = unique_org("kranked"), f"kr-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="writer")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="viewer")
    base = {"org": org, "namespace": ns}
    loop = asyncio.get_running_loop()
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:

        async def post(
            op: str, body: dict[str, Any], token: str, request_id: str = ""
        ) -> httpx.Response:
            headers = {"Authorization": f"Bearer {token}"}
            if request_id:
                headers["X-Request-Id"] = request_id
            return await past_rate_limit(
                lambda: c.post(f"/v1/{op}", json={**base, **body}, headers=headers)
            )

        async def report() -> dict[str, Any]:
            r = await post("knowledge.inspect", {"sample_limit": 0}, viewer)
            assert r.status_code == 200, r.text[:400]
            out = r.json()
            assert not [line for line in out["skipped"] if line.startswith("postings")]
            assert "lexical_ranks_from_text" in out["coverage"]["rules_run"]
            return out

        async def search() -> tuple[list[dict[str, Any]], list[str]]:
            """One lexical search of the namespace: its hits, and how the server ranked
            it, read from the statements the request's tag names in the query log."""
            request_id = f"kranked-{uuid.uuid4().hex[:16]}"
            body = {
                "query": "zanzibar",
                "search_mode": "lexical",
                "namespace_scope": "this",
                "top_k": 3,
            }
            r = await post("knowledge.search", body, viewer, request_id)
            assert r.status_code == 200, r.text[:400]
            assert r.headers["x-request-id"] == request_id
            sent = await _tagged(ch, f"knowledge.search {request_id}")
            return r.json()["results"], _ranked_by(_kinds(sent))

        async def searched(method: str) -> list[dict[str, Any]]:
            """The hits of the first search the server ranked by `method`. The server
            keeps an org's state, so a search follows the worker's row by up to
            `STATE_CACHE_SECONDS`; every search until then returns the document too."""
            deadline = loop.time() + _STATE_KEPT_SECONDS
            while True:
                hits, ranked = await search()
                assert [hit["source_uri"] for hit in hits] == ["docs/guide.md"], hits
                if ranked == [method]:
                    return hits
                assert loop.time() < deadline, f"the server ranked by {ranked}, not {method}"
                await asyncio.sleep(2.0)

        for name, text in (
            ("guide", "The rollout checklist names the zanzibar gate."),
            ("notes", "Notes on the weekly review of the rollout."),
            ("plan", "The plan lists what ships after the review."),
        ):
            r = await post(
                "knowledge.add", {"source_uri": f"docs/{name}.md", "content": text}, writer
            )
            assert r.status_code == 200, r.text[:400]
        model = (await report())["chunks"]["embedder_model"]

        # Complete, with a chunk row for each rankable chunk: no finding, and the
        # server ranks the namespace from its postings.
        assert await _postings_pass(ch, org, ns, model) == "complete"
        complete = await report()
        held = complete["postings"]
        assert held["state"] == "complete"
        assert held["chunk_rows"] == held["rankable_chunks"] >= 3
        assert "lexical_ranks_from_text" not in {f["code"] for f in complete["findings"]}
        from_postings = await searched("postings")

        # A reset the worker has answered: the report reads `filling` at once, and the
        # server ranks the same search from the chunks' text once its kept state expired.
        asked = _loom(tmp_path, "lexical-postings-reset", "--org", org, "--namespace", ns)
        assert asked.returncode == 0, asked.stderr[-400:]
        assert "ranks from chunk text" in asked.stdout
        assert await _postings_pass(ch, org, ns, model) == "reset"
        assert (await report())["postings"]["state"] == "filling"
        from_text = await searched("text")
        assert from_text == from_postings
