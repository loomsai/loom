"""A document's `replaces` links, against a live server: a write that names a document
it replaces closes that document's open marks in the same call, a read of the replaced
document names its replacer (or says it cannot be read), a rename answers the old
address with the new one, and a list can leave replaced documents out.

A defect these fail on: a replaced document whose marks stay open, or whose close names
an address instead of the edge, or whose history does not name the replacer; a mark that
opens on a replaced document; a get or a hit on a replaced document without
`replaced_by`; an unreadable replacer named; a frontmatter entry that refuses a write or
links nothing without a warning, or a parse record that keeps the warning of an entry a
later save linked; a link that outlives its declaration or its replacer;
`exclude_replaced` that keeps a replaced document or drops another; a refusal whose text
says whether the document exists; a list longer than its setting that writes anything.

Skips without LOOM_BASE_URL.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

SOURCE, OLD, NEW = "kb/refunds.md", "adr/0007.md", "adr/0012.md"
SOURCE_TEXT = "# Refunds\n\nUnopened items can be returned within 30 days.\n"
OLD_TEXT = "# ADR-0007: Refund window\n\nRefunds are accepted within 30 days of delivery.\n"
NEW_TEXT = "# ADR-0012: Refund window\n\nRefunds are accepted within 14 days of delivery.\n"


class _Loom:
    """One org and namespace, written as a person with a writer token."""

    def __init__(self, url: str, mint: Callable[..., str]) -> None:
        self.url, self.mint, self.org = url, mint, unique_org("replaces")
        self.ns = f"rp-{uuid.uuid4().hex[:8]}"
        self.token = self.person([self.ns], "writer")

    def person(self, namespaces: list[str], role: str) -> str:
        return self.mint(
            org=self.org,
            namespaces=namespaces,
            roles=[role],
            subject="ada@example.com",
            is_service_account=False,
        )

    def post(
        self,
        op: str,
        body: dict[str, Any],
        *,
        status: int = 200,
        token: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        r = httpx.post(
            f"{self.url}/v1/{op}",
            json={"org": self.org, "namespace": namespace or self.ns, **body},
            headers={"Authorization": f"Bearer {token or self.token}"},
            timeout=120,
        )
        assert r.status_code == status, f"{op}: {r.status_code} {r.text}"
        return r.json()

    def write(self, uri: str, text: str, **fields: Any) -> dict[str, Any]:
        return self.post("knowledge.upsert", {"source_uri": uri, "content": text, **fields})

    def get(self, uri: str) -> dict[str, Any]:
        return self.post("knowledge.get", {"source_uri": uri})

    def replacer(self, uri: str) -> str | None:
        """The address of the document that replaces `uri`, as get names it."""
        by = self.get(uri).get("replaced_by")
        return by["source_uri"] if by else None

    def replaced_close(self, uri: str) -> tuple[str, str]:
        """How the one closed episode of `uri`'s history closed, and the replacer it names."""
        (doc,) = self.post("knowledge.inspect", {"source_uri": uri})["listed"]
        (closed,) = [m["closed"] for m in doc["stale_history"] if m["closed"]]
        return closed["how"], closed["replaced_by"]["source_uri"]

    def listed(self, **fields: Any) -> dict[str, dict[str, Any]]:
        rows = self.post("knowledge.list", {"limit": 50, **fields})["rows"]
        return {r["source_uri"]: r for r in rows}


@pytest.fixture
def loom(control_plane_url: str, mint_test_token: Callable[..., str]) -> _Loom:
    return _Loom(control_plane_url, mint_test_token)


def _superseding(target: str) -> str:
    return f"---\nsupersedes: {target}\n---\n{NEW_TEXT}"


def test_a_replacing_write_closes_the_marks_in_the_same_call_and_names_the_edge(
    loom: _Loom, ch_client: Any
) -> None:
    loom.write(SOURCE, SOURCE_TEXT)
    loom.write(OLD, OLD_TEXT, derived_from=[{"source_uri": SOURCE, "revision": 1}])
    loom.write(SOURCE, SOURCE_TEXT.replace("30", "14"))
    assert [m["cause"] for m in loom.get(OLD)["stale_sections"]] == ["source"]

    out = loom.write(NEW, NEW_TEXT, replaces=[OLD])
    assert (out["outcome"], out["link_warnings"]) == ("published", [])
    old = loom.get(OLD)
    assert old["stale_sections"] == []
    assert old["replaced_by"] == {
        "readable": True,
        "namespace": loom.ns,
        "source_uri": NEW,
        "title": loom.get(NEW)["title"],
    }
    (named,) = loom.get(NEW)["replaces"]
    assert (named["declared_by"], named["source_uri"], named["live"]) == ("field", OLD, True)

    where = {"org": loom.org, "ns": loom.ns}
    (edge_id,) = ch_client.query(
        "SELECT edge_id FROM loom.document_links FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String} AND kind = 'replaces'",
        parameters={**where, "uri": NEW},
    ).result_rows[0]
    ((is_open, how, parts),) = ch_client.query(
        "SELECT open, closed_how, parts FROM loom.document_marks FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={**where, "uri": OLD},
    ).result_rows
    assert (is_open, how) == (0, "replaced")
    assert {(p["how"], p["replaced_edge"]) for p in json.loads(parts)} == {
        ("replaced", str(edge_id))
    }
    assert NEW not in parts
    assert loom.replaced_close(OLD) == ("replaced", NEW)

    # While a live document replaces it, a revised source opens no mark on it.
    loom.write(SOURCE, SOURCE_TEXT.replace("30", "7"))
    assert loom.get(OLD)["stale_sections"] == []
    # The history still names the replacer once a delete ended its link.
    loom.post("knowledge.delete", {"source_uri": NEW})
    assert loom.replaced_close(OLD) == ("replaced", NEW)


def test_a_hit_names_its_replacer_or_says_it_cannot_be_read(loom: _Loom) -> None:
    other = f"rp-other-{uuid.uuid4().hex[:6]}"
    loom.write(OLD, OLD_TEXT)
    admin = loom.person(["*"], "writer")
    out = loom.post(
        "knowledge.upsert",
        {
            "source_uri": NEW,
            "content": _superseding(f"knowledge:{loom.ns}/{OLD}"),
            "title": "ADR-0012: Refund window",
        },
        token=admin,
        namespace=other,
    )
    assert (out["outcome"], out["link_warnings"]) == ("published", [])

    def hit(token: str) -> dict[str, Any]:
        hits = loom.post(
            "knowledge.search",
            {"query": "ADR-0007 refund window 30 days delivery", "top_k": 10},
            token=token,
        )["results"]
        return next(h for h in hits if h["source_uri"] == OLD)

    seen = hit(loom.person([loom.ns, other], "viewer"))
    assert seen["replaced_by"] == {
        "readable": True,
        "namespace": other,
        "source_uri": NEW,
        "title": "ADR-0012: Refund window",
    }
    assert seen["stale_note"].startswith(
        f" (replaced by [{other}/{NEW}] ADR-0012: Refund window: read that one instead)"
    )
    assert "document_replaced" in seen["use_guidance"]["reasons"]
    assert seen["use_guidance"]["next_step"] == "recheck_source"

    hidden = hit(loom.person([loom.ns], "viewer"))
    assert hidden["replaced_by"] == {
        "readable": False,
        "namespace": "",
        "source_uri": "",
        "title": "",
    }
    assert hidden["stale_note"].startswith(" (replaced by a document you cannot read)")
    assert NEW not in json.dumps(hidden) and other not in json.dumps(hidden)


def test_a_rename_answers_the_old_address_with_the_new_one(loom: _Loom) -> None:
    # The new document first, then the old one deleted.
    loom.write(OLD, OLD_TEXT)
    loom.write(NEW, NEW_TEXT, replaces=[OLD])
    loom.post("knowledge.delete", {"source_uri": OLD})
    old = loom.get(OLD)
    assert old["found"] is False and old["replaced_by"]["source_uri"] == NEW
    (named,) = loom.get(NEW)["replaces"]
    assert (named["source_uri"], named["live"]) == (OLD, False)
    # The old document deleted first: the new one can still name it.
    loom.write("adr/0008.md", OLD_TEXT)
    loom.post("knowledge.delete", {"source_uri": "adr/0008.md"})
    loom.write("adr/0013.md", NEW_TEXT, replaces=["adr/0008.md"])
    assert loom.replacer("adr/0008.md") == "adr/0013.md"


def test_a_rename_into_another_namespace_outlives_the_replacers_next_edit(loom: _Loom) -> None:
    other = f"rp-other-{uuid.uuid4().hex[:6]}"
    admin = loom.person(["*"], "writer")
    loom.post("knowledge.upsert", {"source_uri": OLD, "content": OLD_TEXT}, token=admin)
    target = f"knowledge:{loom.ns}/{OLD}"
    loom.post(
        "knowledge.upsert",
        {"source_uri": NEW, "content": _superseding(target)},
        token=admin,
        namespace=other,
    )
    loom.post("knowledge.delete", {"source_uri": OLD})
    # A metadata edit parses the text again, and a resent field names the deleted target.
    for body in ({"tags": ["adr"]}, {"replaces": [target]}):
        loom.post(
            "knowledge.update_metadata", {"source_uri": NEW, **body}, token=admin, namespace=other
        )
        old = loom.post("knowledge.get", {"source_uri": OLD}, token=admin)
        assert old["found"] is False and old["replaced_by"]["source_uri"] == NEW


def test_exclude_replaced_leaves_replaced_documents_out_of_lists_and_folders(
    loom: _Loom,
) -> None:
    loom.write(OLD, OLD_TEXT)
    loom.write(NEW, NEW_TEXT, replaces=[OLD])
    loom.write("adr/0013.md", "# ADR-0013: Shipping\n\nOrders ship in two days.\n")
    rows = loom.listed(fields=["title"])
    assert set(rows) == {OLD, NEW, "adr/0013.md"}
    assert rows[OLD]["replaced_by"]["source_uri"] == NEW
    assert "replaced_by" not in rows[NEW]
    assert set(loom.listed(exclude_replaced=True)) == {NEW, "adr/0013.md"}
    folder = loom.listed(delimiter="/", uri_prefix=["adr/"], exclude_replaced=True)
    assert set(folder) == {NEW, "adr/0013.md"}


def test_frontmatter_entries_never_refuse_a_write_and_each_unlinked_one_warns(
    loom: _Loom,
) -> None:
    text = f'---\nreplaces: [kb/never-written.md, "knowledge:Bad Name/x.md"]\n---\n{NEW_TEXT}'
    out = loom.write(NEW, text)
    assert out["outcome"] == "published"
    assert {(w["code"], w["key"], w["declared"], w["detail"]) for w in out["link_warnings"]} == {
        ("replaces_unknown", "replaces", "kb/never-written.md", ""),
        ("bad_syntax", "replaces", "knowledge:Bad Name/x.md", "not a namespace"),
    }
    assert all(w["message"].startswith("Stored; replaces: ") for w in out["link_warnings"])
    assert loom.get(NEW)["replaces"] == []
    many = ", ".join(f"kb/{i}.md" for i in range(11))
    out = loom.write("adr/0014.md", f"---\nreplaces: {many}\n---\n{NEW_TEXT}")
    assert [w["detail"] for w in out["link_warnings"] if w["code"] == "limit_exceeded"] == ["11"]


def test_a_same_text_save_that_links_an_entry_takes_its_warning_off_the_record(
    loom: _Loom, ch_client: Any
) -> None:
    other = f"rp-other-{uuid.uuid4().hex[:6]}"
    admin = loom.person(["*"], "writer")
    loom.post(
        "knowledge.upsert", {"source_uri": OLD, "content": OLD_TEXT}, token=admin, namespace=other
    )
    text = _superseding(f"knowledge:{other}/{OLD}")

    def recorded() -> list[str]:
        result = ch_client.query(
            "SELECT link_warnings FROM loom.document_parses FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND source_uri = {uri:String}",
            parameters={"org": loom.org, "ns": loom.ns, "uri": NEW},
        )
        return [w["code"] for (raw,) in result.result_rows for w in json.loads(raw)]

    # Written without a grant on the other namespace, then saved again as it is with one.
    assert [w["code"] for w in loom.write(NEW, text)["link_warnings"]] == ["replaces_unknown"]
    assert recorded() == ["replaces_unknown"]
    again = loom.post("knowledge.upsert", {"source_uri": NEW, "content": text}, token=admin)
    assert again["link_warnings"] == [] and recorded() == []


def test_a_link_ends_with_its_declaration_and_with_its_replacer(loom: _Loom) -> None:
    loom.write(OLD, OLD_TEXT)
    loom.write(NEW, _superseding(OLD))
    assert loom.replacer(OLD) == NEW
    assert [r["declared_by"] for r in loom.get(NEW)["replaces"]] == ["frontmatter"]
    loom.write(NEW, NEW_TEXT)
    assert loom.replacer(OLD) is None and loom.get(NEW)["replaces"] == []
    loom.write("adr/0013.md", NEW_TEXT, replaces=[OLD])
    assert loom.replacer(OLD) == "adr/0013.md"
    loom.post("knowledge.delete", {"source_uri": "adr/0013.md"})
    assert loom.replacer(OLD) is None


def test_update_metadata_links_and_unlinks_without_a_revision(loom: _Loom) -> None:
    loom.write(OLD, OLD_TEXT)
    loom.write(NEW, NEW_TEXT)
    out = loom.post("knowledge.update_metadata", {"source_uri": NEW, "replaces": [OLD]})
    assert out["updated"] is True
    assert loom.replacer(OLD) == NEW and loom.get(NEW)["revision"] == 1
    loom.post("knowledge.update_metadata", {"source_uri": NEW, "replaces": []})
    assert loom.replacer(OLD) is None


def test_a_missing_and_an_unreachable_document_are_refused_alike(loom: _Loom) -> None:
    other = f"rp-other-{uuid.uuid4().hex[:6]}"
    admin = loom.person(["*"], "writer")
    loom.post(
        "knowledge.upsert",
        {"source_uri": OLD, "content": OLD_TEXT},
        token=admin,
        namespace=other,
    )
    refusals = [
        loom.post(
            "knowledge.upsert",
            {"source_uri": NEW, "content": NEW_TEXT, "replaces": [target]},
            status=422,
        )
        for target in ("adr/never-written.md", f"knowledge:{other}/{OLD}")
    ]
    assert refusals[0] == refusals[1]
    assert refusals[0]["detail"]["reason"] == "replaces_unknown"
    assert loom.get(NEW)["found"] is False


def test_a_list_past_its_setting_is_refused_and_writes_nothing(loom: _Loom) -> None:
    loom.write(OLD, OLD_TEXT)
    names = [OLD, *[f"adr/{i:04d}.md" for i in range(100, 110)]]
    body = {"source_uri": NEW, "content": NEW_TEXT}
    refused = loom.post("knowledge.upsert", {**body, "replaces": names}, status=422)["detail"]
    assert (refused["reason"], refused["count"], refused["limit"]) == ("replaces_limit", 11, 10)
    assert "setting knowledge_replaces_max" in refused["message"]
    sources = [{"source_uri": f"kb/{i}.md", "revision": 1} for i in range(51)]
    refused = loom.post("knowledge.upsert", {**body, "derived_from": sources}, status=422)["detail"]
    assert (refused["reason"], refused["count"], refused["limit"]) == ("derived_from_limit", 51, 50)
    assert loom.get(NEW)["found"] is False and loom.replacer(OLD) is None
