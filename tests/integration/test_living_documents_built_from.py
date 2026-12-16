"""A page built from other documents, against a live server: it records the revision of
each source it used, is marked in the call that revises or deletes one, is rebuilt or
confirmed, and is read in both directions.

A defect these fail on: an edge row whose columns differ from what the write named (or
whose reverse row is missing); a source revision that marks no page, or a reindex that
marks one; a title edit that its reindex leaves to the links leg to mark; an unchanged
rebuild that leaves the mark open; a confirm over an older revision that clears it; a
dropped source whose part stays open; a restore that loses the page's sources, or a new
document at a deleted page's address that takes them; a marked page without anchors whose
write answers no source mark, whose delete leaves it open or whose restore loses it; a
source back to the text used that inspect serves as plain `live`; a refusal whose text
says whether a source exists.

Skips without LOOM_BASE_URL.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.knowledge.app import link_pass
from server.knowledge.app.anchor_pass import AnchorPassResult
from server.knowledge.domain.document_links import target_key
from tests.integration._in_process import run
from tests.integration._resources import unique_org

A, B, PAGE = "kb/refunds.md", "kb/shipping.md", "kb/customer-faq.md"
A_TEXT = "# Refunds\n\nUnopened items can be returned within 30 days.\n"
B_TEXT = "# Shipping\n\nDomestic orders arrive in 3 to 5 business days.\n"
PAGE_TEXT = "# Customer FAQ\n\nReturns within 30 days; delivery in 3 to 5 business days.\n"


class _Loom:
    """One org and namespace, written as a person with a writer token."""

    def __init__(self, url: str, mint: Callable[..., str]) -> None:
        self.url, self.org = url, unique_org("built-from")
        self.ns = f"bf-{uuid.uuid4().hex[:8]}"
        self.token = mint(
            org=self.org,
            namespaces=[self.ns],
            roles=["writer"],
            subject="ada@example.com",
            is_service_account=False,
        )

    def post(self, op: str, body: dict[str, Any], *, status: int = 200) -> dict[str, Any]:
        r = httpx.post(
            f"{self.url}/v1/{op}",
            json={"org": self.org, "namespace": self.ns, **body},
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=120,
        )
        assert r.status_code == status, f"{op}: {r.status_code} {r.text}"
        return r.json()

    def write(self, uri: str, text: str, **fields: Any) -> dict[str, Any]:
        return self.post("knowledge.upsert", {"source_uri": uri, "content": text, **fields})

    def get(self, uri: str) -> dict[str, Any]:
        return self.post("knowledge.get", {"source_uri": uri})

    def sources(self, uri: str) -> dict[str, tuple[str, int, int]]:
        """The page's `derived_from`: address -> (state, revision used, revision now)."""
        return {
            s["source_uri"]: (s["state"], s["revision"], s["revision_now"])
            for s in self.get(uri)["derived_from"]
        }

    def source_marks(self, uri: str) -> list[dict[str, Any]]:
        return [m for m in self.get(uri)["stale_sections"] if m["cause"] == "source"]


@pytest.fixture
def loom(control_plane_url: str, mint_test_token: Callable[..., str]) -> _Loom:
    out = _Loom(control_plane_url, mint_test_token)
    out.write(A, A_TEXT)
    out.write(B, B_TEXT)
    return out


def _built(loom: _Loom, a: int = 1, b: int = 1, **fields: Any) -> dict[str, Any]:
    sources = [{"source_uri": A, "revision": a}, {"source_uri": B, "revision": b}]
    return loom.write(PAGE, PAGE_TEXT, derived_from=sources, **fields)


def test_the_edges_hold_what_the_write_named(loom: _Loom, ch_client: Any) -> None:
    out = _built(loom, expected_revision=0)
    assert out["outcome"] == "published"
    (source_class,) = ch_client.query(
        "SELECT source_class FROM loom.documents FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": loom.org, "ns": loom.ns, "uri": PAGE},
    ).result_rows[0]
    assert source_class == "derived"
    a = loom.get(A)
    rows = list(
        ch_client.query(
            "SELECT * FROM loom.document_links FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND source_uri = {uri:String} ORDER BY target_uri",
            parameters={"org": loom.org, "ns": loom.ns, "uri": PAGE},
        ).named_results()
    )
    edge = next(r for r in rows if r["target_uri"] == A)
    assert {k: v for k, v in edge.items() if k not in ("edge_id", "checked_at", "version")} == {
        "org": loom.org,
        "namespace": loom.ns,
        "source_uri": PAGE,
        "kind": "derived_from",
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "human:ada@example.com",
        "declared_by": "field",
        "target_namespace": loom.ns,
        "target_uri": A,
        "target_key": target_key(loom.org, loom.ns, A),
        "target_user_id": "-",
        "target_revision": 1,
        "target_sha256": a["content_sha256"],
        "state": "live",
        "target_revision_now": 1,
        "tombstoned_at": None,
    }
    assert [r["target_uri"] for r in rows] == [A, B] and edge["target_key"] != 0
    assert edge["version"] > 0
    reverse = ch_client.query(
        "SELECT count() FROM loom.document_link_targets WHERE org = {org:String}"
        " AND target_namespace = {ns:String} AND target_key = {key:UInt64}"
        " AND edge_id = {edge:UUID}",
        parameters={
            "org": loom.org,
            "ns": loom.ns,
            "key": edge["target_key"],
            "edge": str(edge["edge_id"]),
        },
    ).result_rows
    assert reverse == [(1,)]
    assert loom.sources(PAGE) == {A: ("live", 1, 0), B: ("live", 1, 0)}
    assert loom.source_marks(PAGE) == []


def test_a_source_revision_marks_the_page_in_the_same_call(loom: _Loom) -> None:
    _built(loom)
    loom.write(A, A_TEXT.replace("30", "14"))
    assert loom.sources(PAGE) == {A: ("revised", 1, 2), B: ("live", 1, 0)}
    (mark,) = loom.source_marks(PAGE)
    assert mark["section"] == "" and mark["state"] == "revised"
    assert mark["parts"][0]["kind"] == "derived_from"
    assert "built from kb/refunds.md, now revision 2, was 1" in mark["note"]
    hits = loom.post(
        "knowledge.search",
        {"query": "Customer FAQ returns delivery business days", "top_k": 10},
    )["results"]
    hit = next(h for h in hits if h["source_uri"] == PAGE)
    assert [c["source_uri"] for c in hit["derived_from_changes"]] == [A]
    assert "built from kb/refunds.md" in hit["stale_note"]
    assert hit["use_guidance"]["freshness"]["source"] == "changed"


def test_a_deleted_source_marks_the_page_and_a_rebuild_without_it_drops_it(loom: _Loom) -> None:
    _built(loom)
    loom.post("knowledge.delete", {"source_uri": B})
    assert loom.sources(PAGE)[B] == ("deleted", 1, 1)
    # a write without the field keeps the list
    loom.write(PAGE, PAGE_TEXT + "\nMore.\n")
    assert set(loom.sources(PAGE)) == {A, B}
    rebuilt = loom.write(PAGE, PAGE_TEXT, derived_from=[{"source_uri": A, "revision": 1}])
    assert [m["cause"] for m in rebuilt["marks_cleared"]] == ["source"]
    assert loom.sources(PAGE) == {A: ("live", 1, 0)}
    assert loom.source_marks(PAGE) == []


def test_a_restore_brings_the_sources_back_and_a_new_document_there_names_none(
    loom: _Loom,
) -> None:
    _built(loom)
    loom.post("knowledge.delete", {"source_uri": PAGE})
    assert loom.post("knowledge.restore", {"source_uri": PAGE})["restored"] is True
    assert set(loom.sources(PAGE)) == {A, B}
    loom.post("knowledge.delete", {"source_uri": PAGE})
    loom.post("knowledge.add", {"source_uri": PAGE, "content": "# Holidays\n\nClosed on May 1.\n"})
    assert loom.get(PAGE)["derived_from"] == []
    (source,) = loom.post("knowledge.inspect", {"source_uri": A})["listed"]
    assert source["derived_into"] == []


def test_a_marked_page_without_anchors_answers_closes_and_reopens_its_source_mark(
    loom: _Loom,
) -> None:
    """The page declares no anchor, so its source mark is its only open mark: a write of
    its text that sends no derived_from lists it open, the delete closes it and the
    restore opens it again."""
    _built(loom)
    loom.write(A, A_TEXT.replace("30", "14"))
    edited = loom.write(PAGE, PAGE_TEXT + "\nMore.\n")
    assert [(m["cause"], m["parts"]) for m in edited["marks_open"]] == [
        ("source", [f"knowledge:{loom.ns}/{A}"])
    ]
    deleted = loom.post("knowledge.delete", {"source_uri": PAGE})
    assert [(m["cause"], m["parts"]) for m in deleted["marks_cleared"]] == [
        ("source", [f"knowledge:{loom.ns}/{A}"])
    ]
    assert loom.post("knowledge.restore", {"source_uri": PAGE})["restored"] is True
    (mark,) = loom.source_marks(PAGE)
    assert mark["state"] == "revised"


def test_inspect_reads_both_directions(loom: _Loom) -> None:
    _built(loom)
    (page,) = loom.post("knowledge.inspect", {"source_uri": PAGE})["listed"]
    assert {s["source_uri"] for s in page["derived_from"]} == {A, B}
    (source,) = loom.post("knowledge.inspect", {"source_uri": A})["listed"]
    assert [(d["source_uri"], d["revision"], d["state"]) for d in source["derived_into"]] == [
        (PAGE, 1, "live")
    ]
    assert source["derived_into_more"] is False


def test_a_reindex_marks_nothing_and_an_unchanged_rebuild_clears_the_mark(loom: _Loom) -> None:
    _built(loom)
    loom.post("knowledge.update_metadata", {"source_uri": A, "reindex": True})
    assert loom.source_marks(PAGE) == []
    loom.write(A, A_TEXT.replace("30", "14"))
    now = loom.get(A)["revision"]
    (mark,) = loom.source_marks(PAGE)
    conflict = loom.post(
        "knowledge.update_metadata",
        {
            "source_uri": PAGE,
            "confirm": [{"section": "", "seen_source": {"source_uri": A, "revision": 1}}],
        },
    )
    assert conflict["outcome"] == "conflict"
    (result,) = conflict["confirm_results"]
    assert (result["result"], result["revision_now"]) == ("conflict", now)
    assert loom.source_marks(PAGE) == [mark]
    rebuilt = _built(loom, a=now)
    assert rebuilt["outcome"] == "unchanged"
    assert [m["mark_id"] for m in rebuilt["marks_cleared"]] == [mark["mark_id"]]
    assert loom.sources(PAGE)[A] == ("live", now, 0)


def test_a_title_edit_marks_the_page_at_the_sources_next_revision(loom: _Loom) -> None:
    """The edit keeps the revision and marks nothing; its reindex is a new revision whose
    title differs from the one used, marked in that call, and the links leg then finds
    nothing left to write."""
    _built(loom)
    loom.post("knowledge.update_metadata", {"source_uri": A, "title": "Refund policy"})
    assert loom.source_marks(PAGE) == []
    loom.post(
        "knowledge.update_metadata",
        {"source_uri": A, "title": "Refunds and returns", "reindex": True},
    )
    assert loom.sources(PAGE) == {A: ("revised", 1, 2), B: ("live", 1, 0)}
    (mark,) = loom.source_marks(PAGE)
    result = AnchorPassResult()
    run(lambda: link_pass.observe_documents(loom.org, [(loom.ns, A)], result))
    assert (result.links_checked, result.links_changed, result.source_parts_raised) == (1, 0, 0)
    assert loom.source_marks(PAGE) == [mark]


def test_a_source_back_to_the_text_used_reads_returned_on_get_and_inspect(loom: _Loom) -> None:
    _built(loom)
    loom.write(A, A_TEXT.replace("30", "14"))
    loom.write(A, A_TEXT)
    got = loom.sources(PAGE)
    assert got == {A: ("returned", 1, 3), B: ("live", 1, 0)}
    (page,) = loom.post("knowledge.inspect", {"source_uri": PAGE})["listed"]
    inspected = {
        s["source_uri"]: (s["state"], s["revision"], s["revision_now"])
        for s in page["derived_from"]
    }
    assert inspected == got


def test_a_confirm_at_the_live_revision_clears_the_part(loom: _Loom) -> None:
    _built(loom)
    loom.write(A, A_TEXT.replace("30", "14"))
    out = loom.post(
        "knowledge.update_metadata",
        {
            "source_uri": PAGE,
            "confirm": [{"section": "", "seen_source": {"source_uri": A, "revision": 2}}],
            "note": "the FAQ quotes no refund window",
        },
    )
    assert [r["result"] for r in out["confirm_results"]] == ["cleared"]
    assert loom.source_marks(PAGE) == []
    assert loom.sources(PAGE)[A] == ("live", 2, 0)


def test_an_older_revision_marks_the_page_at_once(loom: _Loom) -> None:
    loom.write(A, A_TEXT.replace("30", "14"))
    _built(loom, a=1)
    assert loom.sources(PAGE)[A] == ("revised", 1, 2)
    assert len(loom.source_marks(PAGE)) == 1


def test_a_missing_and_an_unreadable_source_are_refused_alike(
    loom: _Loom, mint_test_token: Callable[..., str]
) -> None:
    other = f"bf-other-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=loom.org, namespaces=["*"], roles=["writer"])
    r = httpx.post(
        f"{loom.url}/v1/knowledge.upsert",
        json={"org": loom.org, "namespace": other, "source_uri": A, "content": A_TEXT},
        headers={"Authorization": f"Bearer {admin}"},
        timeout=120,
    )
    assert r.status_code == 200, r.text
    refusals = [
        loom.post(
            "knowledge.upsert",
            {"source_uri": PAGE, "content": PAGE_TEXT, "derived_from": [source]},
            status=422,
        )
        for source in (
            {"source_uri": "kb/never-written.md", "revision": 1},
            {"namespace": other, "source_uri": A, "revision": 1},
        )
    ]
    assert refusals[0] == refusals[1]
    assert refusals[0]["detail"]["reason"] == "derived_from_unknown"
    assert loom.post("knowledge.get", {"source_uri": PAGE})["found"] is False
