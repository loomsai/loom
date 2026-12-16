"""namespace.tune against a live Loom + ClickHouse.

A namespace whose writer double-encodes values by hand and tags rows `billing`, with no
guide and no categories: tune drafts a `billing` category and a guide from the key
layout, and no extraction rule, before and after memory.set_from_messages writes there,
since none of the flagged rows came from extraction; `skipped` says so once it writes.
Each draft cites live revisions memory.get serves, names its write and guard, and the
first tune writes nothing: the memory rows, the guide and the categories are as they
were. A token narrowed to one user and a token for another namespace are refused.

namespace.tune_apply then applies the drafts a person selected, by id: the guide and the
category are written once, a repeat changes nothing, a write to the namespace between the
preview and the apply leaves the guide draft applicable, the answer's undo puts the guide
back, no stored memory or document is rewritten, and two parallel applies of one plan
write each draft once.

A relation three rows state through memory.bulk_set drafts a relation verb under the name
facts.list serves for it; the draft's reject, sent as written, keeps the next tune from
drafting it again.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import (  # noqa: E402
    memory_rows,
    past_rate_limit,
    unique_org,
)

ORG = unique_org("tune")


@pytest.mark.asyncio
async def test_tune_drafts_from_the_rows_and_changes_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    # An org of its own: the snapshot reads the whole org, and the other tests here write to ORG.
    org = unique_org("tune-drafts")
    ns = f"tu-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="writer")
    # namespace.tune is a viewer op: the drafts are read with a viewer's token.
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="tuner")
    base = {"org": org, "namespace": ns}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:

        async def post(op: str, body: dict[str, Any], token: str = writer) -> dict[str, Any]:
            r = await c.post(
                f"/v1/{op}",
                json={**base, **body},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, (op, r.text[:400])
            return r.json()

        # Eight double-encoded invoices tagged `billing`, and two plain rows.
        for n in range(8):
            await post(
                "memory.set",
                {
                    "agent": "importer",
                    "memory_key": f"billing/inv-{n}",
                    "value": json.dumps({"invoice": n, "total": 10 * n}),
                    "tags": ["billing"],
                },
            )
        for n in range(2):
            await post(
                "memory.set",
                {
                    "agent": "bot",
                    "memory_key": f"billing/note-{n}",
                    "value": f"Invoices go out on day {n + 1}.",
                    "tags": ["billing"],
                },
            )

        def snapshot() -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
            """The memory rows (`memory_rows`) and the categories, at their latest
            versions (FINAL)."""
            rows = memory_rows(ch_client, org)
            cats = ch_client.query(
                "SELECT name, category_id, description, tombstoned_at FROM loom.categories"
                " FINAL WHERE org = {org:String} ORDER BY name",
                parameters={"org": org},
            ).result_rows
            return rows, [tuple(r) for r in cats]

        before = snapshot()
        out = await post("namespace.tune", {"sample_limit": 3}, viewer)
        assert out["model_used"] is False
        # Extraction writes nothing here yet: the one skipped note says no rule is drafted.
        assert [s.split(",")[0] for s in out["skipped"]] == [
            "extraction: no live memory here records extraction from messages as its source"
        ], out["skipped"]
        by_target = {p["target"]: p for p in out["proposals"]}

        # The double-encoded rows were written by hand (memory.set), which extraction
        # instructions never reach: no extraction rule is drafted for them.
        assert "extraction_instructions.request" not in by_target

        assert "an admin of the namespace" in out["extraction_policy_unavailable"]

        category = by_target["namespace.category"]
        assert category["proposed"] == "billing" and category["evidence"]["supporting_count"] == 10
        assert category["apply"]["op"] == "namespace.register_category"
        assert set(category["affected_agents"]) == {"importer", "bot"}
        cited = category["evidence"]["supporting"][0]
        served = await post(
            "memory.get", {"agent": cited["agent"], "memory_key": cited["memory_key"]}
        )
        assert (cited["memory_id"], cited["content_sha256"]) == (
            served["memory_id"],
            served["content_sha256"],
        )
        # The entity extractor may tag the row between the two reads: a newer version.
        assert int(served["version"]) >= int(cited["version"])

        guide = by_target["namespace.guide"]
        assert guide["current_revision"] == 0 and guide["apply"]["args"]["expected_revision"] == 0
        # The text names the prefix and holds no count; the rationale states it.
        assert "- `billing/…`\n" in guide["proposed"] and "memories" not in guide["proposed"]
        assert "`billing/` 10" in guide["rationale"]

        assert snapshot() == before
        assert (await post("namespace.guide_get", {}))["found"] is False

        # Extraction now writes here, but none of the flagged rows came from it: the rule
        # would rest on no row it reaches, so none is drafted, and `skipped` says why.
        await post(
            "memory.set_from_messages",
            {
                "agent": "chat",
                "messages": [{"role": "user", "content": "Invoices go out on Fridays."}],
            },
        )
        out = await post("namespace.tune", {"sample_limit": 3}, viewer)
        assert not [p for p in out["proposals"] if p["target"] == "extraction_instructions.request"]
        assert any(
            s.startswith(
                "extraction: none of the memories the audit cited for double-encoded values "
                "(double_encoded_values)"
            )
            for s in out["skipped"]
        ), out["skipped"]


@pytest.mark.asyncio
async def test_a_stated_relation_drafts_its_verb_and_the_reject_stops_the_next_draft(
    control_plane_url: str, mint_test_token: Any
) -> None:
    ns = f"tv-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="tune-admin")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:

        async def post(op: str, body: dict[str, Any]) -> dict[str, Any]:
            r = await past_rate_limit(
                lambda: c.post(
                    f"/v1/{op}",
                    json={"org": ORG, "namespace": ns, **body},
                    headers={"Authorization": f"Bearer {admin}"},
                )
            )
            assert r.status_code == 200, (op, r.text[:400])
            return r.json()

        async def verb_drafts() -> list[dict[str, Any]]:
            tuned = await post("namespace.tune", {"min_rows": 3})
            return [p for p in tuned["proposals"] if p["target"] == "namespace.ontology"]

        entries = [
            {
                "memory_key": f"ownership/service-{n}",
                "value": f"Team {n} maintains service {n}.",
                "memory_type": "semantic",
                "relations": [[f"team-{n}", "maintains", f"service-{n}"]],
            }
            for n in range(3)
        ]
        await post("memory.bulk_set", {"agent": "importer", "entries": entries})
        drafts: list[dict[str, Any]] = []
        deadline = asyncio.get_running_loop().time() + 30
        while not drafts and asyncio.get_running_loop().time() < deadline:
            drafts = await verb_drafts()
            await asyncio.sleep(0.2)
        stored = {r["relation"] for r in (await post("facts.list", {"limit": 10}))["rows"]}
        (draft,) = drafts
        assert draft["apply"]["args"]["kind"] == "relation_verb"
        assert {draft["proposed"]} == stored  # the verb as the triples store it
        await post(draft["reject"]["op"], draft["reject"]["args"])
        assert await verb_drafts() == []


@pytest.mark.asyncio
async def test_a_narrowed_or_foreign_token_cannot_tune(
    control_plane_url: str, mint_test_token: Any
) -> None:
    from server.auth.jwt import mint_token

    ns = f"tu-{uuid.uuid4().hex[:6]}"
    body = {"org": ORG, "namespace": ns}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        anonymous = await c.post("/v1/namespace.tune", json=body)
        if anonymous.status_code == 200:
            pytest.skip("the server does not enforce auth")
        pinned = mint_token(
            subject="sa:tune-pinned",
            org=ORG,
            namespaces=[ns],
            roles=["writer"],
            ttl_seconds=600,
            is_service_account=True,
            read_scope="own_user",
            read_user_id="u1",
        )
        foreign = mint_test_token(org=ORG, namespaces=[f"{ns}-other"], roles=["writer"])
        named = {"proposals": [{"target": "namespace.guide", "id": "0" * 16}]}
        for token in (pinned, foreign):
            for op, extra in (("namespace.tune", {}), ("namespace.tune_apply", named)):
                r = await c.post(
                    f"/v1/{op}",
                    json={**body, **extra},
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert r.status_code == 403, (op, r.text[:300])


# ------------------------------------------------------------------ namespace.tune_apply


class _Namespace:
    """One fresh namespace with a writer's token, and the calls the apply tests make."""

    def __init__(self, c: httpx.AsyncClient, mint_test_token: Any, org: str = ORG) -> None:
        self.c = c
        self.org = org
        self.ns = f"ta-{uuid.uuid4().hex[:8]}"
        self.base = {"org": org, "namespace": self.ns}
        self.writer = mint_test_token(
            org=org, namespaces=[self.ns], roles=["writer"], subject="tune-writer"
        )

    async def send(self, op: str, body: dict[str, Any], **headers: str) -> httpx.Response:
        """The op's answer; a call the namespace's rate limit refuses is sent again."""
        return await past_rate_limit(
            lambda: self.c.post(
                f"/v1/{op}",
                json={**self.base, **body},
                headers={"Authorization": f"Bearer {self.writer}", **headers},
            )
        )

    async def post(self, op: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        r = await self.send(op, body or {})
        assert r.status_code == 200, (op, r.text[:400])
        return r.json()

    async def write_rows(self, prefix: str, count: int, tag: str = "billing") -> None:
        for n in range(count):
            await self.post(
                "memory.set",
                {
                    "agent": "importer",
                    "memory_key": f"{prefix}/row-{uuid.uuid4().hex[:8]}",
                    "value": f"Invoice {n} of {prefix} goes out on day {n + 1}.",
                    "tags": [tag],
                },
            )

    async def drafts(self) -> dict[str, dict[str, Any]]:
        """The guide and category drafts `namespace.tune` answers now, by target."""
        out = await self.post("namespace.tune", {"sample_limit": 1})
        return {
            p["target"]: p
            for p in out["proposals"]
            if p["target"] in ("namespace.category", "namespace.guide")
        }

    def stored_categories(self, ch_client: Any) -> list[str]:
        """The name of every stored category row of the namespace, replaced rows included."""
        rows = ch_client.query(
            "SELECT name FROM loom.categories WHERE org = {org:String} AND namespace = {ns:String}"
            " ORDER BY name",
            parameters={"org": self.org, "ns": self.ns},
        ).result_rows
        return [str(r[0]) for r in rows]


def _selected(*drafts: dict[str, Any]) -> list[dict[str, Any]]:
    """Drafts as a client sends them back: the target, the id and the revision, no value."""
    return [
        {"target": d["target"], "id": d["id"], "current_revision": d["current_revision"]}
        for d in drafts
    ]


def _statuses(out: dict[str, Any]) -> list[str]:
    return [r["status"] for r in out["results"]]


@pytest.mark.asyncio
async def test_selected_drafts_apply_and_a_repeat_changes_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The category and the guide a person selected are written as drafted, once, by the
    caller; the same proposals sent again find nothing left to apply; and the audit row
    names the drafts without their text."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        ns = _Namespace(c, mint_test_token)
        await ns.write_rows("billing", 6)
        drafts = await ns.drafts()
        category, guide = drafts["namespace.category"], drafts["namespace.guide"]
        proposals = _selected(category, guide)

        # A proposal that carries a value, and an id sent twice, are refused whole.
        widened = [{**proposals[1], "proposed": "# A guide nobody reviewed"}]
        for refused in (widened, [proposals[0], proposals[0]]):
            r = await ns.send("namespace.tune_apply", {"proposals": refused})
            assert r.status_code == 422, r.text[:300]

        out = await ns.post("namespace.tune_apply", {"proposals": proposals})
        assert _statuses(out) == ["applied", "applied"], out
        assert (out["applied"], out["not_proposed"], out["failed"]) == (2, 0, 0)
        applied_category, applied_guide = out["results"]
        assert (applied_category["revision"], applied_category["undo"]) == (None, None)
        assert applied_category["detail"].startswith("Corrected by registering the category again")
        assert applied_guide["revision"] == 1
        assert applied_guide["undo"] == {
            "op": "namespace.guide_set",
            "restore_revision": 0,
            "expected_revision": 1,
        }
        # The answer holds neither value.
        assert guide["proposed"] not in json.dumps(out)
        assert "Memories tagged" not in json.dumps(out)

        stored = await ns.post("namespace.guide_get")
        assert (stored["found"], stored["revision"], stored["content"]) == (
            True,
            1,
            guide["proposed"],
        )
        assert stored["updated_by"].endswith("tune-writer"), stored["updated_by"]
        (listed,) = (await ns.post("namespace.list_categories"))["categories"]
        assert (listed["name"], listed["description"]) == (
            category["proposed"],
            category["apply"]["args"]["description"],
        )

        again = await ns.post("namespace.tune_apply", {"proposals": proposals})
        assert _statuses(again) == ["not_proposed", "not_proposed"], again
        assert (await ns.post("namespace.guide_get"))["revision"] == 1
        assert ns.stored_categories(ch_client) == ["billing"]

        admin = mint_test_token(org=ORG, namespaces=[ns.ns], roles=["admin"], subject="auditor")

        async def listed() -> httpx.Response | None:
            r = await past_rate_limit(
                lambda: c.post(
                    "/v1/audit.list",
                    json={**ns.base, "limit": 100},
                    headers={"Authorization": f"Bearer {admin}"},
                )
            )
            assert r.status_code == 200, r.text[:300]
            applied = [x for x in r.json()["rows"] if x["event_type"] == "namespace.tune_apply"]
            return r if len(applied) >= 2 else None

        # The transport's row lands after the call answers.
        r = await eventually(listed, description="the two applies' audit rows")
        rows = [x for x in r.json()["rows"] if x["event_type"] == "namespace.tune_apply"]
        assert len(rows) == 2, r.text[:600]
        assert guide["proposed"] not in r.text and "Memories tagged" not in r.text
        for p in proposals:
            assert p["id"] in json.dumps(rows), (p, rows)


@pytest.mark.asyncio
async def test_a_write_between_preview_and_apply_leaves_the_guide_draft_applicable(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Ten rows written under a listed prefix after the preview: a guide draft whose text
    carried row counts would have another id by now and could not be applied."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        ns = _Namespace(c, mint_test_token)
        await ns.write_rows("billing", 6)
        guide = (await ns.drafts())["namespace.guide"]
        await ns.write_rows("billing", 10)

        out = await ns.post("namespace.tune_apply", {"proposals": _selected(guide)})
        assert _statuses(out) == ["applied"], out
        assert (await ns.post("namespace.guide_get"))["content"] == guide["proposed"]


@pytest.mark.asyncio
async def test_an_applied_guide_draft_is_undone_by_the_write_its_answer_points_at(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The undo an applied guide draft answers is enough to put the guide back: the
    revision to read the earlier text from and the revision to expect; 0 means there was
    no guide, and the undo clears it."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        ns = _Namespace(c, mint_test_token)
        written = "# Billing notes\n\nWritten by hand: one row per invoice.\n"
        first = await ns.post("namespace.guide_set", {"content": written, "expected_revision": 0})
        assert first["written"] and first["revision"] == 1
        await ns.write_rows("billing", 6)
        guide = (await ns.drafts())["namespace.guide"]
        assert guide["current_revision"] == 1 and guide["proposed"].startswith(written.rstrip())

        out = await ns.post("namespace.tune_apply", {"proposals": _selected(guide)})
        (applied,) = out["results"]
        assert (applied["status"], applied["revision"]) == ("applied", 2), out
        undo = applied["undo"]
        assert undo == {"op": "namespace.guide_set", "restore_revision": 1, "expected_revision": 2}

        earlier = await ns.post("namespace.guide_get", {"revision": undo["restore_revision"]})
        undone = await ns.post(
            undo["op"],
            {"content": earlier["content"], "expected_revision": undo["expected_revision"]},
        )
        assert undone["written"] and undone["revision"] == 3
        assert (await ns.post("namespace.guide_get"))["content"] == written

        # A namespace that had no guide: the undo sends an empty text, which clears it.
        bare = _Namespace(c, mint_test_token)
        await bare.write_rows("billing", 6)
        out = await bare.post(
            "namespace.tune_apply",
            {"proposals": _selected((await bare.drafts())["namespace.guide"])},
        )
        undo = out["results"][0]["undo"]
        assert (undo["restore_revision"], undo["expected_revision"]) == (0, 1), out
        undone = await bare.post(
            undo["op"], {"content": "", "expected_revision": undo["expected_revision"]}
        )
        assert undone["written"]
        assert (await bare.post("namespace.guide_get"))["found"] is False


@pytest.mark.asyncio
async def test_apply_rewrites_no_stored_memory_or_document(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Applying a guide and a category changes configuration only: every memory row and
    every document and chunk of the org is, by count and content hash, as it was."""
    org = unique_org("tune-apply")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        ns = _Namespace(c, mint_test_token, org)
        await ns.write_rows("billing", 6)
        await ns.post(
            "knowledge.upsert",
            {"source_uri": "docs/billing.md", "content": "# Billing\nInvoices go out weekly."},
        )

        def stored() -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[Any, ...]]]:
            documents = ch_client.query(
                "SELECT namespace, source_uri, version, content_sha256, superseded_at"
                " FROM loom.documents FINAL WHERE org = {org:String}"
                " ORDER BY namespace, source_uri, version",
                parameters={"org": org},
            ).result_rows
            chunks = ch_client.query(
                "SELECT namespace, source_uri, chunk_idx, cityHash64(content), doc_superseded_at"
                " FROM loom.chunks WHERE org = {org:String}"
                " ORDER BY namespace, source_uri, chunk_idx, ingested_at",
                parameters={"org": org},
            ).result_rows
            return (
                memory_rows(ch_client, org),
                [tuple(r) for r in documents],
                [tuple(r) for r in chunks],
            )

        before = stored()
        assert len(before[0]) == 6 and len(before[1]) == 1 and before[2]

        drafts = await ns.drafts()
        out = await ns.post(
            "namespace.tune_apply",
            {"proposals": _selected(drafts["namespace.category"], drafts["namespace.guide"])},
        )
        assert _statuses(out) == ["applied", "applied"], out
        # Both writes are stored before the rows are compared.
        assert (await ns.post("namespace.guide_get"))["revision"] == 1
        assert ns.stored_categories(ch_client) == ["billing"]
        assert stored() == before


@pytest.mark.asyncio
async def test_the_same_idempotency_key_returns_the_stored_answer_and_writes_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A repeat under one Idempotency-Key answers what the first call answered, `applied`
    included, and runs nothing; the key with another body is refused."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        ns = _Namespace(c, mint_test_token)
        await ns.write_rows("billing", 6)
        drafts = await ns.drafts()
        body = {"proposals": _selected(drafts["namespace.category"], drafts["namespace.guide"])}
        key = {"Idempotency-Key": f"tune-apply-{uuid.uuid4().hex}"}

        first = await ns.send("namespace.tune_apply", body, **key)
        assert first.status_code == 200 and _statuses(first.json()) == ["applied"] * 2, first.text
        second = await ns.send("namespace.tune_apply", body, **key)
        assert second.status_code == 200, second.text
        assert second.json()["results"] == first.json()["results"]
        assert (await ns.post("namespace.guide_get"))["revision"] == 1
        assert ns.stored_categories(ch_client) == ["billing"]

        other = await ns.send("namespace.tune_apply", {**body, "min_rows": 6}, **key)
        assert other.status_code == 409, other.text
        assert other.json()["detail"]["code"] == "IDEMPOTENT_CONFLICT"

        # Without the key the handler runs, and finds nothing left to apply.
        unkeyed = await ns.post("namespace.tune_apply", body)
        assert _statuses(unkeyed) == ["not_proposed"] * 2, unkeyed


@pytest.mark.asyncio
async def test_two_parallel_applies_of_one_plan_write_each_draft_once(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Two calls with the same proposals and no key, sent together: each draft is
    `applied` in one answer and not in the other, the guide advances by one revision and
    the category's name holds one stored row. The drafts' own guards hold this: the
    guide's expected revision and the category's `absent` precondition."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        ns = _Namespace(c, mint_test_token)
        await ns.write_rows("billing", 6)
        drafts = await ns.drafts()
        body = {"proposals": _selected(drafts["namespace.category"], drafts["namespace.guide"])}

        answers = await asyncio.gather(
            ns.send("namespace.tune_apply", body), ns.send("namespace.tune_apply", body)
        )
        assert [r.status_code for r in answers] == [200, 200], [r.text[:300] for r in answers]
        for position, target in enumerate(("namespace.category", "namespace.guide")):
            statuses = [r.json()["results"][position]["status"] for r in answers]
            assert statuses.count("applied") == 1, (target, statuses)
            assert "failed" not in statuses, (target, [r.text[:400] for r in answers])
        assert (await ns.post("namespace.guide_get"))["revision"] == 1
        assert ns.stored_categories(ch_client) == ["billing"]
