"""Document writes record their sections and anchors: the parse record and the anchor
rows a write stores are read back from ClickHouse and through `knowledge.outline`, field
by field; a write answers its `anchor_warnings`, the record keeps them and
`knowledge.list` counts them; a metadata-only write stores no parse record; a delete
tombstones both, a restore and a move record the text again, and an erasure leaves no
row. On a repository indexed in this process: every channel resolves at the indexed
head, unchanged sections keep their rows, the scope follows its order, and a writer who
cannot read the repository is answered as for an unknown one."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import shutil
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.knowledge.domain.anchor_grammar import (  # noqa: E402
    EXPLICIT_ANCHORS_MAX,
    PARSE_VERSION,
    PREFIXLESS_GLOBS_MAX,
    AnchorRules,
    anchor_key,
    row_inputs,
)
from server.knowledge.domain.sections import DOCUMENT_KEY, keyed, to_record  # noqa: E402
from tests.integration._indexed_repo import Repo, index_commit  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("kanchor")
REPO = "0a1b2c3d4e"  # a repository no deployment configures
TEXT = (
    "---\npaths: [src/billing.py, '!src/secret.py']\nowner: ada\nreplaces: doc://old.md\n---\n"
    "# Guide\n\nIntro.\n\n## Billing\n\n<!-- loom:covers src/billing.py#charge -->\n\n"
    "Call `charge_card`.\n"
)
NEGATION = {
    "code": "bad_syntax",
    "declared": "!src/secret.py",
    "channel": "frontmatter",
    "section": "",
    "detail": "negation",
}
UNKNOWN = {
    "code": "repository_unknown",
    "declared": f"repo:{REPO}",
    "channel": "",
    "section": "",
    "detail": "tag",
}
# The frontmatter's `replaces` names no document: stored, not linked.
UNLINKED = {"code": "replaces_unknown", "key": "replaces", "declared": "doc://old.md", "detail": ""}


def _stored(served: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Served warnings as the record keeps them: each answer carries its sentence
    (`text`), which the record does not store."""
    assert all(w["text"] for w in served), served
    return [{k: v for k, v in w.items() if k != "text"} for w in served]


def _ns() -> str:
    return f"ka-{uuid.uuid4().hex[:8]}"


def _rows(ch_client: Any, table: str, ns: str, uri: str) -> list[dict[str, Any]]:
    result = ch_client.query(
        f"SELECT * FROM {table} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " AND source_uri = {uri:String} ORDER BY ALL",
        parameters={"org": ORG, "ns": ns, "uri": uri},
    )
    return [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]


def _document(ch_client: Any, ns: str, uri: str) -> dict[str, Any]:
    rows = _rows(ch_client, "loom.documents", ns, uri)
    return max(rows, key=lambda r: r["version"])


async def _add(a: Any, uri: str, text: str = TEXT, **fields: Any) -> dict[str, Any]:
    body = {"source_uri": uri, "content": text, "title": "Guide", **fields}
    return await a.call("knowledge.add", body)


@pytest.mark.asyncio
async def test_a_write_records_its_sections_and_anchors(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri = _ns(), f"doc://guide-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        out = await _add(a, uri, tags=[f"repo:{REPO}"])
        outline = await a.call("knowledge.outline", {"source_uri": uri})
        listed = await a.call("knowledge.list", {})
    assert _stored(out["anchor_warnings"]) == [NEGATION, UNKNOWN]
    assert [{k: v for k, v in w.items() if k != "message"} for w in out["link_warnings"]] == [
        UNLINKED
    ]

    doc = _document(ch_client, ns, uri)
    sections = keyed(uri, TEXT, [])
    guide, billing = (s for s in sections if s.path)
    (rec,) = _rows(ch_client, "loom.document_parses", ns, uri)
    assert (
        rec
        == {
            "org": ORG,
            "namespace": ns,
            "source_uri": uri,
            "agent": "w",
            "user_id": doc["user_id"],
            "session_id": doc["session_id"],
            "actor": doc["actor"],
            "doc_version": doc["version"],
            "revision": 1,
            "content_sha256": doc["content_sha256"],
            "parse_version": PARSE_VERSION,
            "rules_digest": AnchorRules().digest(),
            "inputs_sha256": row_inputs([f"repo:{REPO}"], 0, ""),
            "repo_ids": [REPO],
            "scope_via": "tag",
            "scope_ref": "",
            "auto_anchors": 0,  # on, but no index of the scope was read: none found yet
            "sections": [c._asdict() for c in to_record(sections)],
            "properties": {"owner": "ada"},
            "properties_skipped": [],
            "fm_links": [{"kind": "replaces", "address": "doc://old.md"}],
            "fm_auto_anchors": -1,
            "fm_check": -1,
            "anchor_warnings": rec["anchor_warnings"],
            "link_warnings": rec["link_warnings"],
            "explicit_anchors": 2,
            "parsed_at": rec["parsed_at"],
            "tombstoned_at": None,
            "version": rec["version"],
            "md_links": [],
            "md_links_cut": 0,
            "content_bytes": len(TEXT.encode()),
            "section_bytes": [len(TEXT[s.start : s.end].encode()) for s in sections],
        }
    )
    assert json.loads(rec["anchor_warnings"]) == [NEGATION, UNKNOWN]
    assert json.loads(rec["link_warnings"]) == [UNLINKED]

    rows = {r["kind"]: r for r in _rows(ch_client, "loom.document_anchors", ns, uri)}
    assert set(rows) == {"file", "symbol"}
    file, symbol = rows["file"], rows["symbol"]
    for row in (file, symbol):
        assert (row["org"], row["namespace"], row["source_uri"]) == (ORG, ns, uri)
        assert (row["agent"], row["user_id"], row["session_id"], row["actor"]) == (
            "w",
            doc["user_id"],
            doc["session_id"],
            doc["actor"],
        )
        assert (row["repo_id"], row["code_namespace"], row["resolvable"]) == ("", "", 0)
        assert (row["state"], row["reason"]) == ("unresolved", "repository_unknown")
        assert (row["checked_commit"], row["anchored_commit"], row["tombstoned_at"]) == (
            "",
            "",
            None,
        )
    assert (file["anchor_key"], file["section_key"], file["section_path"]) == (
        anchor_key(DOCUMENT_KEY, "frontmatter", "src/billing.py"),
        DOCUMENT_KEY,
        [],
    )
    assert (file["channel"], file["declared_in"], file["declared"]) == (
        "frontmatter",
        "paths",
        "src/billing.py",
    )
    assert (file["path"], file["qualified_name"], file["tracks"]) == ("src/billing.py", "", 0)
    assert (symbol["anchor_key"], symbol["section_key"], symbol["section_path"]) == (
        anchor_key(billing.key, "inline", "src/billing.py#charge"),
        billing.key,
        ["Guide", "Billing"],
    )
    assert (symbol["channel"], symbol["declared_in"], symbol["section_sha256"]) == (
        "inline",
        "",
        billing.text_hash,
    )
    assert (symbol["path"], symbol["qualified_name"], symbol["tracks"]) == ("", "*", 1)

    entries = {tuple(e["path"]): e for e in outline["sections"]}
    assert (entries[("Guide",)]["section_key"], entries[("Guide",)]["address"]) == (
        guide.key,
        "Guide",
    )
    entry = entries[("Guide", "Billing")]
    assert (entry["section_key"], entry["address"], entry["section_sha256"]) == (
        billing.key,
        "Billing",
        billing.text_hash,
    )
    (served,) = entry["anchors"]
    assert (served["declared"], served["state"], served["reason"]) == (
        "src/billing.py#charge",
        "unresolved",
        "repository_unknown",
    )
    assert (served["code_details"], served["path"], served["name"]) == (False, "", "")
    assert [a["declared"] for a in outline["document_anchors"]] == ["src/billing.py"]
    # no configured repository the caller reads: automatic anchors read as off
    assert outline["document_anchors"][0]["coverage_only"] == "auto_off"
    assert _stored(outline["anchor_warnings"]) == [NEGATION, UNKNOWN]
    assert (outline["scope_via"], outline["repositories"], outline["anchors_current"]) == (
        "tag",
        [],
        True,
    )
    (listed_doc,) = [d for d in listed["rows"] if d["source_uri"] == uri]
    assert listed_doc["anchor_warnings"] == 2


@pytest.mark.asyncio
async def test_a_metadata_write_writes_no_parse_row(control_plane_url: str, ch_client: Any) -> None:
    from loom import Agent

    ns, uri = _ns(), f"doc://meta-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await _add(a, uri)
        (before,) = _rows(ch_client, "loom.document_parses", ns, uri)
        anchors = _rows(ch_client, "loom.document_anchors", ns, uri)
        await a.call(
            "knowledge.update_metadata",
            {"source_uri": uri, "description": "billing notes", "tags": ["team:billing"]},
        )
        (after,) = _rows(ch_client, "loom.document_parses", ns, uri)
        assert after == before
        assert _rows(ch_client, "loom.document_anchors", ns, uri) == anchors
        # a `repo:` tag changes the scope: the write parses again
        await a.call("knowledge.update_metadata", {"source_uri": uri, "tags": [f"repo:{REPO}"]})
    (scoped,) = _rows(ch_client, "loom.document_parses", ns, uri)
    assert scoped["version"] > before["version"]
    assert (scoped["scope_via"], scoped["repo_ids"]) == ("tag", [REPO])
    assert scoped["revision"] == before["revision"]


@pytest.mark.asyncio
async def test_bulk_add_answers_each_entrys_anchor_warnings(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, tag = _ns(), uuid.uuid4().hex[:6]
    entries = [
        {"source_uri": f"doc://plain-{tag}", "content": "# Plain\n\nNo anchors.\n"},
        {"source_uri": f"doc://bad-{tag}", "content": TEXT, "tags": [f"repo:{REPO}"]},
        {"source_uri": f"doc://none-{tag}", "content": "---\npaths: [src/a.py]\n---\n# A\n"},
    ]
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        out = await a.call("knowledge.bulk_add", {"entries": entries})
    warnings = {o["source_uri"]: _stored(o["anchor_warnings"]) for o in out["outcomes"]}
    assert warnings == {
        f"doc://plain-{tag}": [],
        f"doc://bad-{tag}": [NEGATION, UNKNOWN],
        f"doc://none-{tag}": [
            {
                "code": "no_repository_scope",
                "declared": "",
                "channel": "",
                "section": "",
                "detail": "",
            }
        ],
    }
    for e in entries:
        (rec,) = _rows(ch_client, "loom.document_parses", ns, e["source_uri"])
        assert rec["doc_version"] == _document(ch_client, ns, e["source_uri"])["version"]


@pytest.mark.asyncio
async def test_warnings_are_answered_and_stored(control_plane_url: str, ch_client: Any) -> None:
    """A mistyped glob, more globs without a directory than a document keeps, more anchors
    than it keeps and no repository scope: the write answers each and the record keeps
    them."""
    from loom import Agent

    ns, uri = _ns(), f"doc://over-{uuid.uuid4().hex[:6]}"
    globs = ", ".join(f"'**/*.e{i}'" for i in range(PREFIXLESS_GLOBS_MAX + 1))
    names = (" ".join(f"#Name{j}x{i}" for i in range(100)) for j in range(6))
    markers = "\n".join(f"<!-- loom:covers {line} -->" for line in names)
    text = f"---\nglobs: [{globs}]\npaths: ['src/{{a.py']\n---\n# Guide\n\n{markers}\n"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        out = await _add(a, uri, text)

    def warning(code: str, declared: str = "", channel: str = "", detail: str = "") -> Any:
        return {
            "code": code,
            "declared": declared,
            "channel": channel,
            "section": "",
            "detail": detail,
        }

    assert _stored(out["anchor_warnings"]) == [
        warning("bad_syntax", "src/{a.py", "frontmatter", "unbalanced_braces"),
        warning("limit_exceeded", detail=f"explicit_anchors:{EXPLICIT_ANCHORS_MAX}"),
        warning("limit_exceeded", detail=f"prefixless_globs:{PREFIXLESS_GLOBS_MAX}"),
        warning("no_repository_scope"),
    ]
    (rec,) = _rows(ch_client, "loom.document_parses", ns, uri)
    assert json.loads(rec["anchor_warnings"]) == _stored(out["anchor_warnings"])
    rows = _rows(ch_client, "loom.document_anchors", ns, uri)
    assert len(rows) == rec["explicit_anchors"] <= EXPLICIT_ANCHORS_MAX
    assert sum(r["kind"] == "glob" for r in rows) == PREFIXLESS_GLOBS_MAX


@pytest.mark.asyncio
async def test_a_delete_tombstones_the_record_and_the_anchors(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri = _ns(), f"doc://gone-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await _add(a, uri)
        await a.call("knowledge.delete", {"source_uri": uri})
        (rec,) = _rows(ch_client, "loom.document_parses", ns, uri)
        assert rec["tombstoned_at"] is not None
        anchors = _rows(ch_client, "loom.document_anchors", ns, uri)
        assert len(anchors) == 2 and all(r["tombstoned_at"] is not None for r in anchors)
        again = await _add(a, uri)
    assert _stored(again["anchor_warnings"]) == [
        NEGATION,
        {"code": "no_repository_scope", "declared": "", "channel": "", "section": "", "detail": ""},
    ]
    (rec,) = _rows(ch_client, "loom.document_parses", ns, uri)
    assert rec["tombstoned_at"] is None and rec["revision"] == again["revision"]
    live = [
        r for r in _rows(ch_client, "loom.document_anchors", ns, uri) if r["tombstoned_at"] is None
    ]
    assert {r["reason"] for r in live} == {"no_repository_scope"}


def _live(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r["tombstoned_at"] is None]


@pytest.mark.asyncio
async def test_frontmatter_never_becomes_a_section_and_markers_stay_out_of_the_text(
    control_plane_url: str,
) -> None:
    """The outline lists no entry for a frontmatter's last key, a section's text holds no
    marker line, and dropping the marker leaves the section's hash as it was."""
    from loom import Agent

    ns, uri = _ns(), f"doc://fm-{uuid.uuid4().hex[:6]}"
    unmarked = TEXT.replace("<!-- loom:covers src/billing.py#charge -->\n\n", "")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await _add(a, uri)
        marked = await a.call(
            "knowledge.outline", {"source_uri": uri, "section_path": ["Guide", "Billing"]}
        )
        await a.call("knowledge.upsert", {"source_uri": uri, "content": unmarked, "title": "Guide"})
        plain = await a.call("knowledge.outline", {"source_uri": uri})
    assert [e["path"] for e in marked["sections"]] == [["Guide"], ["Guide", "Billing"]]
    assert "loom:" not in (marked["section_content"] or "")
    assert "charge_card" in (marked["section_content"] or "")
    hashes = [e["section_sha256"] for e in marked["sections"]]
    assert [e["section_sha256"] for e in plain["sections"]] == hashes


@pytest.mark.asyncio
async def test_a_restore_records_the_text_again_with_the_same_keys(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri = _ns(), f"doc://back-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await _add(a, uri)
        (rec,) = _rows(ch_client, "loom.document_parses", ns, uri)
        keys = {r["anchor_key"] for r in _rows(ch_client, "loom.document_anchors", ns, uri)}
        await a.call("knowledge.delete", {"source_uri": uri})
        restored = await a.call("knowledge.restore", {"source_uri": uri})
    assert restored["restored"], restored
    (back,) = _rows(ch_client, "loom.document_parses", ns, uri)
    assert back["tombstoned_at"] is None and back["version"] > rec["version"]
    assert back["sections"] == rec["sections"]
    live = _live(_rows(ch_client, "loom.document_anchors", ns, uri))
    assert {r["anchor_key"] for r in live} == keys


@pytest.mark.asyncio
async def test_a_move_records_the_arrival_and_tombstones_the_source(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    src, dst, uri = _ns(), _ns(), f"doc://moved-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=src, agent="w", base_url=control_plane_url) as a:
        await _add(a, uri)
        (rec,) = _rows(ch_client, "loom.document_parses", src, uri)
        keys = {r["anchor_key"] for r in _rows(ch_client, "loom.document_anchors", src, uri)}
        out = await a.call("knowledge.move", {"to_namespace": dst, "source_uris": [uri]})
    assert [r["moved"] for r in out["results"]] == [True], out
    (left,) = _rows(ch_client, "loom.document_parses", src, uri)
    assert left["tombstoned_at"] is not None
    assert _live(_rows(ch_client, "loom.document_anchors", src, uri)) == []
    (arrived,) = _rows(ch_client, "loom.document_parses", dst, uri)
    assert arrived["tombstoned_at"] is None and arrived["sections"] == rec["sections"]
    live = _live(_rows(ch_client, "loom.document_anchors", dst, uri))
    assert {r["anchor_key"] for r in live} == keys


@pytest.mark.slow
@pytest.mark.asyncio
async def test_erasure_leaves_no_parse_record_and_no_anchor(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """A namespace's erasure and a user's take every parse record and anchor row of
    theirs; another user's document keeps its own."""
    from loom import Agent

    erased, shared, tag = _ns(), _ns(), uuid.uuid4().hex[:6]
    user = f"ada-{tag}"
    admin = mint_test_token(org=ORG, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    theirs = mint_test_token(org=ORG, namespaces=[shared], read_user_id=user)
    other = mint_test_token(org=ORG, namespaces=[shared], read_user_id=f"bo-{tag}")
    docs = {(erased, f"doc://ns-{tag}"), (shared, f"doc://user-{tag}")}
    async with Agent(
        org=ORG, namespace=erased, agent="w", base_url=control_plane_url, api_key=admin
    ) as a:
        await _add(a, f"doc://ns-{tag}")
    for tok, uri in ((theirs, f"doc://user-{tag}"), (other, f"doc://kept-{tag}")):
        async with Agent(
            org=ORG, namespace=shared, agent="w", base_url=control_plane_url, api_key=tok
        ) as w:
            await _add(w, uri)
    for ns, uri in docs:
        assert _rows(ch_client, "loom.document_parses", ns, uri)
    async with Agent(
        org=ORG, namespace=erased, agent="w", base_url=control_plane_url, api_key=admin
    ) as a:
        by_ns = await a.erasure.request_namespace(erased, requester="ops@example.com")
        by_user = await a.erasure.request_user_id(user, requester="ops@example.com")
    for result in (by_ns, by_user):
        assert result["status"] == "completed", result
        steps = {s["step"]: s for s in result["steps"]}
        assert steps["living_documents.delete"]["rows_affected"] == 3  # a record, two anchors
    for ns, uri in docs:
        assert _rows(ch_client, "loom.document_parses", ns, uri) == []
        assert _rows(ch_client, "loom.document_anchors", ns, uri) == []
    assert len(_rows(ch_client, "loom.document_anchors", shared, f"doc://kept-{tag}")) == 2


# ---- In-process, on a repository indexed in this process ----
#
# The handlers run in this process, as the writer each case names: the registry is the
# test's own snapshot and the index is ClickHouse's, so a writer who cannot read the
# repository is a token without its code namespace.

BILLING_PY = """def charge(card, amount):
    return amount


class Invoice:
    def total(self):
        return 0
"""


@dataclasses.dataclass
class _Indexed:
    repo: Repo
    trunk: str  # the repository's trunk code namespace
    name: str  # owner/name
    rid: str  # its id
    head: str  # the indexed commit

    async def commit(self, files: dict[str, str | None]) -> str:
        self.head = self.repo.commit(files)
        await index_commit(ORG, self.trunk, self.repo, self.head, list(files))
        return self.head


@pytest.fixture
async def indexed(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Indexed]:
    """acme/widgets-<tag> registered at its trunk with `src/billing.py` indexed."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    await get_client().connect()
    tag = uuid.uuid4().hex[:6]
    name, remote = f"acme/widgets-{tag}", f"https://github.com/acme/widgets-{tag}.git"
    repo = Repo(tmp_path / "widgets")
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-widgets-{tag}",
        repo=name,
        git_dir=str(repo.root / ".git"),
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    # The snapshot set above is the registry the handlers read.
    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    env = _Indexed(repo, cfg.namespace, name, repo_tag(remote).removeprefix("repo:"), "")
    await env.commit({"src/billing.py": BILLING_PY})
    yield env
    set_registry_repos([], frozenset())


@contextlib.contextmanager
def _writer(*namespaces: str) -> Iterator[None]:
    """In-process calls in this block act as a person's writer token on `namespaces`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="it@example.com",
            org=ORG,
            namespaces=namespaces,
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def _upsert(ns: str, uri: str, text: str, **fields: Any) -> list[dict[str, Any]]:
    """`knowledge.upsert` of `text` at `uri`: the warnings it answers."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    fields.setdefault("title", "Guide")
    out = await handle_knowledge_upsert(
        KnowledgeUpsertInput(org=ORG, namespace=ns, source_uri=uri, content=text, **fields)
    )
    return _stored([w.model_dump() for w in out.anchor_warnings])


async def _outline(ns: str, uri: str) -> dict[str, Any]:
    from server.knowledge.api.models_knowledge import KnowledgeOutlineInput
    from server.knowledge.app.document_reads import handle_knowledge_outline

    out = await handle_knowledge_outline(
        KnowledgeOutlineInput(org=ORG, namespace=ns, source_uri=uri)
    )
    return out.model_dump()


def _live_anchors(ch_client: Any, ns: str, uri: str) -> dict[str, dict[str, Any]]:
    rows = _rows(ch_client, "loom.document_anchors", ns, uri)
    return {r["declared"]: r for r in rows if r["tombstoned_at"] is None}


def _served_alike(outline: dict[str, Any]) -> tuple[Any, ...]:
    """What an outline serves of a document's anchors and scope, but its warnings and the
    keys, which hash the document's address."""
    anchors = [a for e in outline["sections"] for a in e["anchors"]] + outline["document_anchors"]
    keyless = [{k: v for k, v in a.items() if not k.endswith("_key")} for a in anchors]
    return outline["scope_via"], outline["repositories"], keyless


def _named(warnings: list[dict[str, Any]], old: str, new: str) -> list[dict[str, Any]]:
    """`warnings` with the repository reference `old` written `new`."""
    return [{**w, "declared": w["declared"].replace(old, new)} for w in warnings]


RESOLVED = (
    "---\npaths: [src/billing.py]\nglobs: 'src/**/*.py'\ncovers: ['#Invoice', src/gone.py]\n"
    "---\n# Guide\n\n## Billing\n\n<!-- loom:covers src/billing.py#charge #nowhere -->\n\n"
    "Call `charge` and read `total`.\n"
)


async def test_frontmatter_keys_and_inline_markers_resolve_at_the_indexed_head(
    indexed: _Indexed, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every channel and form resolves on the index at its head, and the write calls no
    model."""
    from server.code.domain.anchor_globs import compile_glob, stored_name
    from server.llm.client import llm_is_fake
    from server.llm.fake import FakeLLMClient

    assert llm_is_fake(), "the suite runs with LOOM_LLM_PROVIDER=fake"
    calls: list[str] = []

    async def counted(self: Any, system: str, user: str, **kw: Any) -> Any:
        calls.append(system)
        raise AssertionError("a document write called a model")

    monkeypatch.setattr(FakeLLMClient, "complete", counted)
    ns, uri = _ns(), f"doc://resolved-{uuid.uuid4().hex[:6]}"
    with _writer(ns, indexed.trunk):
        warnings = await _upsert(ns, uri, RESOLVED, tags=[f"repo:{indexed.rid}"])
    assert calls == []
    head = indexed.head
    assert warnings == [
        {
            "code": "glob_matches_nothing",
            "declared": "src/gone.py",
            "channel": "frontmatter",
            "section": "",
            "detail": head,
        },
        {
            "code": "symbol_unresolved",
            "declared": "#nowhere",
            "channel": "inline",
            "section": "Billing",
            "detail": f"not_found@{head}",
        },
    ]
    rows = _live_anchors(ch_client, ns, uri)
    assert set(rows) == {"src/billing.py", "src/**/*.py", "#Invoice", "src/gone.py"} | {
        "src/billing.py#charge",
        "#nowhere",
        "total",  # written as code in a section: an automatic anchor
    }
    for r in rows.values():
        assert (r["repo_id"], r["checked_commit"], r["resolvable"]) == (indexed.rid, head, 1)
        assert r["code_namespace"] == indexed.trunk

    def resolved(declared: str) -> tuple[Any, ...]:
        r = rows[declared]
        return (
            r["state"],
            r["reason"],
            r["path"],
            r["qualified_name"],
            r["start_line"],
            r["end_line"],
            r["def_kind"],
            r["tracks"],
            r["cited_names"],
            r["anchored_commit"],
        )

    assert resolved("src/billing.py") == (
        "fresh", "", "src/billing.py", "", 0, 0, "", 0, [], head
    )  # fmt: skip
    assert resolved("#Invoice") == (
        "fresh", "", "src/billing.py", "src.billing::Invoice", 5, 7, "container", 1, ["charge", "total"], head
    )  # fmt: skip
    assert resolved("src/billing.py#charge") == (
        "fresh", "", "src/billing.py", "src.billing::charge", 1, 2, "leaf", 1, [], head
    )  # fmt: skip
    assert resolved("src/gone.py") == ("missing", "", "src/gone.py", "", 0, 0, "", 0, [], "")
    assert resolved("#nowhere") == ("unresolved", "not_found", "", "*", 0, 0, "", 1, [], "")
    glob = compile_glob("src/**/*.py")
    assert not isinstance(glob, str)
    g = rows["src/**/*.py"]
    assert (g["state"], g["path"], g["qualified_name"], g["anchored_commit"]) == (
        "fresh",
        glob.prefix,
        stored_name(glob),
        head,
    )
    assert (g["glob_class"], g["glob_key"], g["glob_re2"], g["glob_rank"]) == (
        glob.cls,
        glob.key,
        glob.re2,
        glob.rank,
    )
    assert {r["channel"] for r in rows.values()} == {"frontmatter", "inline", "automatic"}
    assert rows["src/**/*.py"]["declared_in"] == "globs"


async def test_unchanged_sections_keep_their_anchors_and_a_renamed_heading_its_key(
    indexed: _Indexed, ch_client: Any
) -> None:
    ns, uri = _ns(), f"doc://kept-{uuid.uuid4().hex[:6]}"
    text = (
        "# Guide\n\n## Billing\n\n<!-- loom:covers src/billing.py#charge -->\n\nCharging.\n\n"
        "## Invoices\n\n<!-- loom:covers #Invoice -->\n\nTotals.\n"
    )
    tags = [f"repo:{indexed.rid}"]
    first = indexed.head
    with _writer(ns, indexed.trunk):
        await _upsert(ns, uri, text, tags=tags)
        before = _live_anchors(ch_client, ns, uri)
        second = await indexed.commit({"src/billing.py": "# billing\n" + BILLING_PY})
        edited_text = text.replace("Totals.", "Totals and refunds.")
        await _upsert(ns, uri, edited_text, tags=tags)
        edited = _live_anchors(ch_client, ns, uri)
        await _upsert(ns, uri, edited_text.replace("## Billing", "## Charging"), tags=tags)
    renamed = _live_anchors(ch_client, ns, uri)
    charge, invoice = "src/billing.py#charge", "#Invoice"
    # the section the edit left alone keeps its row as it was, at the first commit
    assert edited[charge] == before[charge]
    assert edited[charge]["anchored_commit"] == first
    # the edited section's anchor is anchored again at the head, where it moved
    assert edited[invoice]["version"] > before[invoice]["version"]
    assert (edited[invoice]["anchored_commit"], edited[invoice]["start_line"]) == (second, 6)
    # a renamed heading keeps its key and anchor; only the section path is versioned
    assert renamed[charge]["section_key"] == before[charge]["section_key"]
    assert renamed[charge]["anchor_key"] == before[charge]["anchor_key"]
    assert renamed[charge]["section_path"] == ["Guide", "Charging"]
    assert renamed[charge]["version"] > edited[charge]["version"]
    assert (renamed[charge]["anchored_commit"], renamed[charge]["start_line"]) == (first, 1)


async def test_scope_order(indexed: _Indexed, ch_client: Any) -> None:
    """The trunk a document is a file of wins over its tags, a tag wins over
    `loom-repo:`, and every spelling of a repository's name scopes it."""
    ns = _ns()
    text = "# Guide\n\n<!-- loom:covers src/billing.py -->\n"

    async def scope(namespace: str, body: str, **fields: Any) -> tuple[str, list[str], str]:
        uri = f"doc://scope-{uuid.uuid4().hex[:6]}"
        await _upsert(namespace, uri, body, **fields)
        (rec,) = _rows(ch_client, "loom.document_parses", namespace, uri)
        return rec["scope_via"], rec["repo_ids"], rec["scope_ref"]

    rid = indexed.rid
    with _writer(ns, indexed.trunk):
        assert await scope(indexed.trunk, text, tags=[f"repo:{REPO}"]) == ("trunk", [rid], "")
        fm = "---\nloom-repo: acme/nothing\n---\n"
        assert await scope(ns, fm + text, tags=[f"repo:{rid}"]) == ("tag", [rid], "")
        for ref in (f"github.com/{indexed.name}", indexed.name, indexed.trunk):
            assert await scope(ns, f"---\nloom-repo: {ref}\n---\n{text}") == (
                "frontmatter",
                [rid],
                ref,
            )
        assert await scope(ns, fm + text) == ("frontmatter", [], "acme/nothing")


async def test_an_unreadable_repository_answers_as_an_unknown_one(
    indexed: _Indexed, ch_client: Any
) -> None:
    """A writer who cannot read the repository gets the warnings a repository Loom does
    not know draws: on a first write, on the same text a reader wrote before, and on a
    new title over it; the outline serves them no code details."""
    from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
    from server.knowledge.app.writes import handle_knowledge_bulk_add

    ns, tag = _ns(), uuid.uuid4().hex[:6]
    rid, name = indexed.rid, indexed.name

    def anchored(frontmatter: str = "") -> str:
        """A missing file and two symbols nothing defines, under one frontmatter block
        that starts with `frontmatter`."""
        return (
            f"---\n{frontmatter}paths: [src/gone.py]\n---\n# Guide\n\n"
            "<!-- loom:covers src/billing.py#charge #nowhere -->\n"
        )

    text = anchored()
    read, uri = f"doc://read-{tag}", f"doc://unknown-{tag}"
    with _writer(ns, indexed.trunk):
        reader = await _upsert(ns, read, text, tags=[f"repo:{rid}"])
        reader_outline = await _outline(ns, read)
    assert {w["code"] for w in reader} == {"glob_matches_nothing", "symbol_unresolved"}
    with _writer(ns):
        unknown = await _upsert(ns, uri, text, tags=[f"repo:{REPO}"])
        same = await _upsert(ns, read, text, tags=[f"repo:{rid}"])
        outline = await _outline(ns, read)  # of the reader's record
        retitled = await _upsert(ns, read, text, tags=[f"repo:{rid}"], title="Billing guide")
        bulk = await handle_knowledge_bulk_add(
            KnowledgeBulkAddInput(
                org=ORG,
                namespace=ns,
                entries=[
                    {"source_uri": f"doc://bulk-r-{tag}", "content": text, "tags": [f"repo:{rid}"]},
                    {
                        "source_uri": f"doc://bulk-u-{tag}",
                        "content": text,
                        "tags": [f"repo:{REPO}"],
                    },
                ],
            )
        )
        named = await _upsert(ns, f"doc://named-{tag}", anchored(f"loom-repo: {name}\n"))
        nothing = await _upsert(ns, f"doc://nothing-{tag}", anchored("loom-repo: acme/nothing\n"))
        named_outline = await _outline(ns, f"doc://named-{tag}")
        nothing_outline = await _outline(ns, f"doc://nothing-{tag}")
    assert unknown == [
        {"code": "repository_unknown", "declared": f"repo:{REPO}", "channel": "",
         "section": "", "detail": "tag"}
    ]  # fmt: skip
    alike = _named(unknown, REPO, rid)
    assert same == retitled == alike
    by_uri = {
        o.source_uri: _stored([w.model_dump() for w in o.anchor_warnings]) for o in bulk.outcomes
    }
    assert by_uri[f"doc://bulk-r-{tag}"] == alike
    assert by_uri[f"doc://bulk-u-{tag}"] == unknown
    assert _named(named, name, "acme/nothing") == nothing
    assert nothing[-1]["code"] == "repository_unknown"
    assert _served_alike(named_outline) == _served_alike(nothing_outline)
    own = _live_anchors(ch_client, ns, f"doc://bulk-r-{tag}")
    assert {(r["resolvable"], r["reason"]) for r in own.values()} == {(0, "repository_unknown")}

    # The outline: code details and the commits a warning names only for a reader.
    served = [a for e in outline["sections"] for a in e["anchors"]] + outline["document_anchors"]
    assert len(served) == 3
    for a in served:
        assert (a["code_details"], a["repo_id"], a["path"], a["name"]) == (False, "", "", "")
        assert (a["anchored_commit"], a["checked_commit"]) == ("", "")
    assert {w["detail"] for w in outline["anchor_warnings"]} == {""}
    assert outline["repositories"] == []
    assert {w["detail"] for w in reader_outline["anchor_warnings"]} == {
        indexed.head,
        f"not_found@{indexed.head}",
    }
    assert reader_outline["repositories"] == [name]
