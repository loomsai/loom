"""Automatic anchors and the switches that turn them off. Over HTTP: a document's own
switch sticks through later text writes and is part of what its parse record was
made from, and a namespace's document rules refuse a repository nobody reads and are
served by `namespace.get`. In process, on a repository indexed in this process: each
level that turns automatic anchors off leaves no automatic row while explicit anchors
still resolve, and a namespace's `document_repo` scopes its untagged documents."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.code.domain.index import repo_documents  # noqa: E402
from server.knowledge.domain.anchor_grammar import row_inputs  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_document_anchors import ORG as INDEXED_ORG  # noqa: E402
from tests.integration.test_document_anchors import (  # noqa: E402
    _Indexed,
    _live_anchors,
    _ns,
    _rows,
    _upsert,
    _writer,
)
from tests.integration.test_document_anchors import indexed as indexed  # noqa: E402  the fixture

ORG = unique_org("kauto")


def _latest(ch_client: Any, table: str, ns: str, uri: str) -> dict[str, Any]:
    result = ch_client.query(
        f"SELECT * FROM {table} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " AND source_uri = {uri:String} ORDER BY version DESC LIMIT 1",
        parameters={"org": ORG, "ns": ns, "uri": uri},
    )
    return dict(zip(result.column_names, result.result_rows[0], strict=True))


@pytest.mark.asyncio
async def test_the_documents_switch_sticks_through_a_later_text_write(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri = f"kauto-{uuid.uuid4().hex[:8]}", "doc://guide.md"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        body = {"source_uri": uri, "title": "Guide", "content": "# Guide\n\nCall `charge`.\n"}
        await a.call("knowledge.add", body)
        out = await a.call("knowledge.update_metadata", {"source_uri": uri, "auto_anchors": False})
        assert (out["updated"], out["auto_anchors"]) == (True, False)
        await a.call("knowledge.upsert", {**body, "content": "# Guide\n\nCall `refund`.\n"})
    assert _latest(ch_client, "loom.documents", ns, uri)["auto_anchors_off"] == 1
    rec = _latest(ch_client, "loom.document_parses", ns, uri)
    assert (rec["inputs_sha256"], rec["auto_anchors"]) == (row_inputs([], 1, ""), 0)


@pytest.mark.asyncio
async def test_a_namespaces_document_rules_refuse_an_unknown_repository_and_are_served(
    control_plane_url: str,
) -> None:
    from loom import Agent
    from loom.errors import LoomError

    ns = f"kauto-{uuid.uuid4().hex[:8]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        register = {"namespace": ns, "owner_email": "owner@example.com"}
        await a.call("namespace.register", register)
        with pytest.raises(LoomError) as refused:
            await a.call("namespace.register", {**register, "document_repo": "acme/nowhere"})
        assert "document_repo: acme/nowhere is unknown to this server" in str(refused.value)
        out = await a.call("namespace.register", {**register, "document_auto_anchors": False})
        rules = out["document_rules"]
        assert (rules["document_auto_anchors"], rules["document_repo"]) == (False, "")
        assert rules["auto_anchors_set_by"]
        got = await a.call("namespace.get", {"namespace": ns})
        assert got["document_rules"]["document_auto_anchors"] is False


# ---- In process, on a repository indexed in this process (`indexed`, in its org) ----

# A file anchor and a symbol anchor beside a name written as code that the repository
# defines (`total`, a method of `Invoice`): with automatic anchors on, `total` is one.
BODY = "# Guide\n\n<!-- loom:covers src/billing.py src/billing.py#charge -->\n\nRead `total`.\n"


async def _rules(ns: str, *, repo: str | None = None, auto_anchors: bool | None = None) -> None:
    """Set the namespace's document rules as the caller in effect."""
    from server.knowledge.app import document_rules

    change = await document_rules.rules_change(
        INDEXED_ORG, document_repo=repo, document_auto_anchors=auto_anchors, protected_prefixes=None
    )
    assert change is not None
    await document_rules.set_namespace_rules(
        INDEXED_ORG, ns, change, actor="it@example.com", channel=""
    )


async def _written(indexed: _Indexed, ns: str, level: str) -> tuple[str, str]:
    """Write BODY in `ns` where `level` turns automatic anchors off, a repository's own
    file in its trunk: (namespace, source_uri)."""
    from server.code.store.index import CodeRepo
    from server.knowledge.api.models_knowledge import (
        KnowledgeUpdateMetadataInput,
        KnowledgeUpsertInput,
    )
    from server.knowledge.app.writes import (
        handle_knowledge_update_metadata,
        handle_knowledge_upsert,
    )

    rid = indexed.rid
    tagged = {"tags": [f"repo:{rid}"]}
    own = {"tags": [repo_documents.KIND_TAG, f"repo:{rid}"]}  # a repository's own file
    uri = f"doc://guide-{uuid.uuid4().hex[:6]}"
    if level == "on":
        await _upsert(ns, uri, BODY, **tagged)
    elif level == "frontmatter":
        await _upsert(ns, uri, "---\nloom-auto-anchors: off\n---\n" + BODY, **tagged)
    elif level == "document":
        await _upsert(ns, uri, BODY.replace("Read", "See"), **tagged)
        await handle_knowledge_update_metadata(
            KnowledgeUpdateMetadataInput(
                org=INDEXED_ORG, namespace=ns, source_uri=uri, auto_anchors=False
            )
        )
        await _upsert(ns, uri, BODY, **tagged)  # a later text write keeps the switch
    elif level == "namespace":
        await _rules(ns, auto_anchors=False)
        await _upsert(ns, uri, BODY, **tagged)
    elif level == "repository":
        off = repo_documents.Options(auto_anchors=False)
        await CodeRepo().set_state(
            INDEXED_ORG, indexed.trunk, repo_documents.STATE_KEY, "off", detail=off.detail()
        )
        await _upsert(ns, uri, BODY, **tagged)
    elif level in ("CHANGELOG.md", "docs/adr/x.md"):  # excluded by default
        ns, uri = indexed.trunk, repo_documents.address(rid, level)
        # Written as the repository's mirror writes it: its text is refused to anyone else.
        await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=INDEXED_ORG, namespace=ns, source_uri=uri, content=BODY, title="Guide", **own
            ),
            review_route="internal:repo-documents",
        )
    else:  # a Loom document whose address the default exclusions name
        assert level == "adr/x.md"
        await _rules(ns, repo=indexed.name)
        uri = f"doc://{level}"
        await _upsert(ns, uri, BODY)
    return ns, uri


@pytest.mark.parametrize(
    "level",
    [
        "frontmatter",
        "document",
        "namespace",
        "repository",
        "CHANGELOG.md",
        "docs/adr/x.md",
        "adr/x.md",
    ],
)
async def test_automatic_anchors_are_off_where_a_level_says_so(
    indexed: _Indexed, ch_client: Any, level: str
) -> None:
    """No name written as code anchors, the explicit anchors still resolve, and the file
    anchor tracks no name."""
    ns = _ns()
    with _writer(ns, indexed.trunk):
        where, uri = await _written(indexed, ns, level)
    rows = _live_anchors(ch_client, where, uri)
    assert set(rows) == {"src/billing.py", "src/billing.py#charge"}, rows
    assert {r["channel"] for r in rows.values()} == {"inline"}
    charge, file = rows["src/billing.py#charge"], rows["src/billing.py"]
    assert (charge["state"], charge["checked_commit"]) == ("fresh", indexed.head)
    assert (file["state"], file["tracks"], file["cited_names"]) == ("fresh", 0, [])
    rec = max(_rows(ch_client, "loom.document_parses", where, uri), key=lambda r: r["version"])
    assert rec["auto_anchors"] == 0


async def test_with_every_level_on_a_name_written_as_code_anchors(
    indexed: _Indexed, ch_client: Any
) -> None:
    ns = _ns()
    with _writer(ns, indexed.trunk):
        _, uri = await _written(indexed, ns, "on")
    rows = _live_anchors(ch_client, ns, uri)
    assert rows["total"]["channel"] == "automatic"
    assert rows["total"]["qualified_name"] == "src.billing::Invoice::total"


async def test_document_repo_scopes_a_namespaces_untagged_documents(
    indexed: _Indexed, ch_client: Any
) -> None:
    """A reader of the repository sets it as the namespace's default; a writer who cannot
    read it is refused it as for a repository Loom does not know."""
    from server.core.errors import ValidationError

    ns, uri = _ns(), f"doc://guide-{uuid.uuid4().hex[:6]}"
    refused = []
    with _writer(ns):
        for ref in (indexed.name, "acme/nothing"):
            with pytest.raises(ValidationError) as e:
                await _rules(ns, repo=ref)
            refused.append(str(e.value).replace(ref, "<ref>"))
    assert refused[0] == refused[1]
    with _writer(ns, indexed.trunk):
        await _rules(ns, repo=indexed.name)
        await _upsert(ns, uri, BODY)
    (rec,) = _rows(ch_client, "loom.document_parses", ns, uri)
    assert (rec["scope_via"], rec["repo_ids"], rec["scope_ref"]) == (
        "default",
        [indexed.rid],
        indexed.name,
    )
    rows = _live_anchors(ch_client, ns, uri)
    assert rows["src/billing.py#charge"]["state"] == "fresh"
    assert rows["total"]["channel"] == "automatic"
