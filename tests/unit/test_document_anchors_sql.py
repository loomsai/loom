"""The statements of parse records and anchors, run as real SQL on clickhouse-local: a
row written comes back with every field, reads are bounded by code namespace and see
the latest version, a read's bound drops tombstones first, a glob's RE2 is matched
against the index's paths, the globs a write stores are found from a path by their
buckets, a user's erasure deletes their keys whole, and a re-verified namespace or user
erasure keeps what was written since its census."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli import hygiene
from server.code.app.repo_scope import AnchorTarget, Repository
from server.code.domain.anchor_globs import buckets, compile_glob, matches
from server.code.domain.index import repo_documents
from server.code.store.index import CodeRepo
from server.erasure.store import steps_living_documents as living_steps
from server.knowledge.app import anchor_reconcile, anchoring
from server.knowledge.domain import anchor_grammar, check_rules, marks
from server.knowledge.domain.anchor_grammar import AnchorRules, AnchorWarning, RepoAnchorOptions
from server.knowledge.domain.anchor_plan import plan, to_resolve
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row, version_ns
from server.knowledge.domain.frontmatter import read_frontmatter
from server.knowledge.domain.md_links import DocLink, TextLinks
from server.knowledge.store import document_anchors, document_marks, document_parses
from server.knowledge.store.document_marks import DocIdentity, DocRow
from server.knowledge.store.document_parses import ParseRow
from server.knowledge.store.documents import DocumentRow
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.document_anchors,
]

AT = datetime(2026, 1, 5, 12, 0, 0, 123000)  # naive UTC, as the write path takes it
HEAD = "c" * 40
BILLING = Repository("0123456789", "acme/billing", "acme-billing")
TEXT = (
    "---\npaths: [src/billing.py]\nowner: ada\nreplaces: doc://old.md\nloom-check: true\n---\n"
    "# Guide\n\n## Billing\n\n<!-- loom:covers #charge -->\n\nCall `charge`.\n"
)


class _TypedCH(KeptCH):
    """KeptCH whose inserts read each row by its table's column types, as the driver
    sends them: inferred from JSON, a `Map` column's object reads as a tuple."""

    async def insert(self, table: str, rows: list[dict[str, Any]], *_: Any, **__: Any) -> None:
        described = await self.query_all(f"DESCRIBE TABLE {table}")
        types = {str(c["name"]): str(c["type"]) for c in described}
        for r in rows:
            cols = ", ".join(r)
            structure = ", ".join(f"{c} {types[c]}" for c in r).replace("'", "\\'")
            data = json.dumps(r, default=str)
            await self.execute(
                f"INSERT INTO {table} ({cols})"
                f" SELECT {cols} FROM format(JSONEachRow, '{structure}', $${data}$$)"
                # a Python tuple, named or not, is a JSON array
                " SETTINGS input_format_json_named_tuples_as_objects = 0"
            )


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    return _TypedCH(
        tmp_path,
        *(ddl(t) for t in ("document_parses", "document_anchors", "code_files")),
        *(ddl(t) for t in ("document_open_marks", "document_marks", "document_mark_events")),
        *(ddl(t) for t in ("code_index_state", "document_rules")),
        *(ddl(t) for t in ("document_links", "document_link_targets")),
        view("document_link_targets_mv"),
    )


def _record(source_uri: str = "doc://guide.md", user_id: str = "ada") -> ParseRow:
    doc = DocumentRow(
        org="acme",
        namespace="docs",
        source_uri=source_uri,
        doc_id="d1",
        title="Guide",
        content=TEXT,
        version=7,
        revision=3,
        ingested_at=AT,
        content_sha256=hashlib.sha256(TEXT.encode()).hexdigest(),
        user_id=user_id,
        actor=f"user:{user_id}",
    )
    parsed = anchor_grammar.parse_document(
        text=TEXT,
        frontmatter=read_frontmatter(TEXT),
        source_uri=source_uri,
        tags=[],
        trunk_repo="0123456789",
        frontmatter_repo_id="",
        repo_path="",
        rules=AnchorRules(),
        document_flag_off=False,
        previous_sections=[],
    )
    warnings = [
        AnchorWarning("symbol_unresolved", "#charge", "inline", "Billing", f"not_found@{HEAD}")
    ]
    return anchoring.record_of(
        doc,
        parsed,
        AnchorRules(repos={"0123456789": RepoAnchorOptions()}),
        warnings,
        writer=doc.actor,
        at=AT,
        rec=None,
        auto_anchors=True,
        text=anchoring.TextFacts(
            TextLinks(
                [DocLink("billing", 12, "setup.md", "", "guide/setup.md", "setup.md")], cut=True
            ),
            *check_rules.sizes(doc.content, parsed.sections),
        ),
    )


def _anchor(
    key: str = "a1",
    *,
    code_namespace: str = "acme-billing",
    user_id: str = "ada",
    version: int = 1,
    **fields: object,
) -> AnchorRow:
    identity = {
        "org": "acme",
        "namespace": "docs",
        "source_uri": "doc://guide.md",
        "agent": "writer",
        "user_id": user_id,
        "session_id": "s1",
        "actor": f"user:{user_id}",
    }
    columns: dict[str, object] = {
        "anchor_key": key,
        "section_key": "billing",
        "section_path": ["Guide", "Billing"],
        "section_sha256": "f" * 64,
        "channel": "inline",
        "kind": "symbol",
        "declared": "#charge",
        "repo_id": "0123456789",
        "code_namespace": code_namespace,
        "path": "src/billing.py",
        "qualified_name": "charge",
        "start_line": 3,
        "end_line": 9,
        "state": "fresh",
        "tracks": 1,
        "cited_names": ["refund"],
        "def_kind": "container",
        "checked_commit": HEAD,
        "checked_path": "src/billing.py",
        "anchored_commit": HEAD,
        "anchored_path": "src/billing.py",
        "anchored_name": "charge",
        "checked_at": AT,
    }
    return anchor_row(identity, version=version, **(columns | fields))


async def test_a_parse_record_comes_back_with_every_field(ch: KeptCH) -> None:
    written = _record()
    await document_parses.insert([written], ch=ch)  # type: ignore[arg-type]
    read = await document_parses.records("acme", "docs", ["doc://guide.md"], ch=ch)  # type: ignore[arg-type]
    assert read["doc://guide.md"] == written
    assert read["doc://guide.md"]["sections"][1].path == ["Guide", "Billing"]


async def test_an_anchor_row_comes_back_with_every_field(ch: KeptCH) -> None:
    written = _anchor()
    await document_anchors.insert([written], ch=ch)  # type: ignore[arg-type]
    found = await document_anchors.for_documents(
        "acme",
        "docs",
        ["doc://guide.md"],
        code_namespaces=["", "acme-billing"],
        ch=ch,  # type: ignore[arg-type]
    )
    assert found == {"doc://guide.md": [written]}


async def test_anchor_reads_are_bounded_by_code_namespace_and_see_the_latest_version(
    ch: KeptCH,
) -> None:
    await document_anchors.insert(  # type: ignore[arg-type]
        [
            _anchor("a1", version=1),
            _anchor("a1", version=2, state="missing"),
            _anchor("a2", code_namespace=""),
            _anchor("a3", code_namespace="acme-other"),
            _anchor("a4", version=5, tombstoned_at=AT),
        ],
        ch=ch,
    )

    async def keys(cns: list[str], *, with_tombstones: bool = True) -> list[tuple[str, str]]:
        found = await document_anchors.for_documents(
            "acme",
            "docs",
            ["doc://guide.md"],
            code_namespaces=cns,
            with_tombstones=with_tombstones,
            ch=ch,  # type: ignore[arg-type]
        )
        return sorted((r["anchor_key"], r["state"]) for r in found.get("doc://guide.md", []))

    assert await keys(["", "acme-billing"]) == [("a1", "missing"), ("a2", "fresh"), ("a4", "fresh")]
    assert await keys(["", "acme-billing"], with_tombstones=False) == [
        ("a1", "missing"),
        ("a2", "fresh"),
    ]
    assert await keys([""]) == [("a2", "fresh")]
    assert await keys([]) == []


async def test_the_read_bound_drops_tombstones_before_live_rows(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document whose sections churn gains tombstoned keys: past the bound, the read
    still holds every live row, here one whose key sorts after every tombstone's."""
    monkeypatch.setattr(document_anchors, "_ROWS_PER_DOCUMENT", 2)
    tombstones = [_anchor(f"t{i}", path="src/a.py", tombstoned_at=AT) for i in range(3)]
    await document_anchors.insert([*tombstones, _anchor("live", path="src/z.py")], ch=ch)  # type: ignore[arg-type]
    # one part, read in key order: unordered, the bound would keep two tombstones
    await ch.execute("OPTIMIZE TABLE loom.document_anchors FINAL")
    found = await document_anchors.for_documents(
        "acme",
        "docs",
        ["doc://guide.md"],
        code_namespaces=["acme-billing"],
        ch=ch,  # type: ignore[arg-type]
    )
    rows = found["doc://guide.md"]
    assert len(rows) == 2
    assert [r["anchor_key"] for r in rows if r["tombstoned_at"] is None] == ["live"]


async def test_page_warning_counts_are_of_live_records(ch: KeptCH) -> None:
    """Fails when a tombstoned record counts, a page that does not read the counts gets
    any, or a bound among the warnings is not handed over with the record's scope."""
    bound = AnchorWarning("limit_exceeded", "", "automatic", "Billing", "automatic:16/17")
    live = _record()
    live["anchor_warnings"] = json.dumps([*json.loads(live["anchor_warnings"]), bound.as_json()])
    gone = {**_record("doc://gone.md"), "tombstoned_at": AT, "version": 10**18}
    await document_parses.insert([live, gone], ch=ch)  # type: ignore[arg-type,list-item]
    heads = {
        ("docs", uri): (live["content_sha256"], 7) for uri in ("doc://guide.md", "doc://gone.md")
    }
    key = ("docs", "doc://guide.md")
    for warnings, counts in ((True, {key: 2}), (False, {})):
        page = await document_parses.page_parses(
            "acme",
            heads,
            warnings=warnings,
            ch=ch,  # type: ignore[arg-type]
        )
        assert page.anchor_warnings == counts
        assert page.properties == {key: live["properties"]}
        held = {
            k: ([json.loads(w) for w in b.warnings], b.repo_ids) for k, b in page.bounds.items()
        }
        assert held == ({key: ([bound.as_json()], live["repo_ids"])} if warnings else {})


async def test_glob_hits_match_each_glob_against_the_paths_under_its_prefix(ch: KeptCH) -> None:
    paths = ["src/a/x.ts", "src/c/y.ts", "lib/z.py", "docs/old.md"]
    values = ", ".join(f"('acme', 'acme-billing', '{p}')" for p in paths)
    await ch.execute(f"INSERT INTO loom.code_files (org, namespace, path) VALUES {values}")
    await ch.execute(
        "INSERT INTO loom.code_files (org, namespace, path, tombstoned_at)"
        " VALUES ('acme', 'acme-billing', 'docs/gone.md', now())"
    )
    globs = [
        compile_glob(g) for g in ("src/{a,b}/*.ts", "src/{d,e}/*.ts", "**/*.py", "docs/gone.md")
    ]
    assert globs[0].cls == "regex"
    hits = await CodeRepo(ch).glob_hits(  # type: ignore[arg-type]
        "acme", "acme-billing", [(g.prefix, g.re2) for g in globs]
    )
    assert hits == {0, 2}
    prefixed = await CodeRepo(
        ch
    ).glob_hits(  # type: ignore[arg-type]
        "acme", "acme-billing", [(g.prefix, g.re2) for g in globs[:2]]
    )
    assert prefixed == {0}


async def _glob_rows(globs: Sequence[str]) -> list[AnchorRow]:
    """The rows a write stores for `globs` declared in a document's frontmatter, in a
    repository not indexed yet: where a glob is stored does not depend on the index."""
    text = "---\nglobs: [" + ", ".join(f"'{g}'" for g in globs) + "]\n---\n# Globs\n"
    doc = DocumentRow(
        org="acme",
        namespace="docs",
        source_uri="doc://globs.md",
        doc_id="d2",
        title="Globs",
        content=text,
        version=1,
        ingested_at=AT,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        user_id="ada",
        actor="user:ada",
    )
    parsed = anchor_grammar.parse_document(
        text=text,
        frontmatter=read_frontmatter(text),
        source_uri=doc.source_uri,
        tags=[],
        trunk_repo=BILLING.repo_id,
        frontmatter_repo_id="",
        repo_path="",
        rules=AnchorRules(),
        document_flag_off=False,
        previous_sections=[],
    )
    target = AnchorTarget(BILLING, "", "", repo_documents.Options())
    inp = anchoring._plan_input(
        doc, parsed, [], None, AnchorRules(), {}, doc.actor, frozenset(), prior=None
    )
    need = to_resolve(inp)
    resolved = await anchoring.resolve_anchors(
        "acme",
        parsed,
        parsed.explicit,
        heads={},
        readable={BILLING.repo_id},
        targets={BILLING.repo_id: target},
        need=need,
    )
    return list(plan(inp, need, resolved.rows, at=AT).rows)


async def test_the_globs_a_write_stores_are_found_from_a_path_by_their_buckets(
    ch: KeptCH,
) -> None:
    """`covering_candidates` finds from a path every stored glob that matches it, and no
    other: the subtree, ext, basename and all classes by their bucket alone, a regex one
    by RE2 as well."""
    globs = [
        "src/**",
        "**/*.ts",
        "src/**/*.test.ts",
        "**",
        "src/{a,b}/*.ts",
        "**/Makefile",
        "lib/*.py",
        "docs/",
    ]
    rows = await _glob_rows(globs)
    assert sorted({r["glob_class"] for r in rows}) == ["all", "basename", "ext", "regex", "subtree"]
    await document_anchors.insert(rows, ch=ch)  # type: ignore[arg-type]
    for path in (
        "src/a/x.ts",
        "src/c/y.test.ts",
        "lib/z.py",
        "lib/deep/z.py",
        "tools/Makefile",
        "docs/guide.md",
    ):
        found = await document_anchors.covering_candidates(
            "acme",
            BILLING.code_namespace,
            paths=[path],
            points=buckets(path),
            files=[path],
            scope=["docs"],
            limit=2_000,
            ch=ch,  # type: ignore[arg-type]
        )
        assert {r["declared"] for r in found} == {
            g for g in globs if matches(compile_glob(g), path)
        }, path


async def test_a_users_erasure_deletes_their_keys_whole(ch: KeptCH) -> None:
    """bob versioned a key Émile wrote: deleting only Émile's version would let FINAL
    serve his again, so the key goes whole. bob's own key stays. Émile's rows keep the
    user id as the token spelled it, `É` included; the step matches it lower-cased."""
    await document_anchors.insert(  # type: ignore[arg-type]
        [
            _anchor("a1", user_id="Émile", version=1),
            _anchor("a1", user_id="bob", version=2),
            _anchor("b1", user_id="bob", version=1),
        ],
        ch=ch,
    )
    await document_parses.insert(  # type: ignore[arg-type]
        [_record("doc://guide.md", "Émile"), _record("doc://other.md", "bob")], ch=ch
    )
    cut = datetime(2100, 1, 1)
    assert (
        await living_steps.count_before(
            "acme",
            "user",
            "Émile",
            spellings=["émile"],
            verified_at=cut,
            ch=ch,  # type: ignore[arg-type]
        )
        == 2
    )
    deleted, touched = await living_steps.delete_by_user("acme", ["émile"], ch=ch)  # type: ignore[arg-type]
    assert deleted == 3
    assert touched == {("docs", "doc://guide.md")}
    left = await ch.query_all("SELECT anchor_key, user_id FROM loom.document_anchors ORDER BY ALL")
    assert left == [{"anchor_key": "b1", "user_id": "bob"}]
    parses = await ch.query_all("SELECT source_uri FROM loom.document_parses")
    assert parses == [{"source_uri": "doc://other.md"}]
    assert (
        await living_steps.count_before(
            "acme",
            "user",
            "Émile",
            spellings=["émile"],
            verified_at=cut,
            ch=ch,  # type: ignore[arg-type]
        )
        == 0
    )


async def test_a_users_erasure_blanks_their_names_in_the_rules_row_and_keeps_the_rest(
    ch: KeptCH,
) -> None:
    """ada set one protected prefix, switched automatic anchors and Agent drafts and wrote
    the row; bo set the other prefix and changed the row last. Erasing ada blanks her
    names, the setter of her prefix among them, and keeps both prefixes protected, bo's
    names and every `set_at`."""
    await ch.execute(
        "INSERT INTO loom.document_rules (org, namespace, agent, user_id, session_id,"
        " document_repo, document_auto_anchors, auto_anchors_set_by, auto_anchors_set_at,"
        " auto_anchors_channel, document_review, review_set_by, review_set_at, review_channel,"
        " updated_by, updated_at, version, protected_prefixes) VALUES"
        " ('acme', 'docs', 'writer', 'ada', 's1', 'r1', 0, 'human:ada',"
        " '2026-01-05 12:00:00.123', 'http', 'agent_drafts', 'human:ada',"
        " '2026-01-05 12:00:00.123', 'http', 'human:bo', '2026-01-06 08:00:00.000', 7,"
        " [('policies/', 'human:ada', '2026-01-05 12:00:00.123'),"
        " ('drafts/', 'human:bo', '2026-01-06 08:00:00.000')])"
    )
    read = (
        "SELECT * EXCEPT (version, protected_prefixes),"
        " arrayMap(p -> (p.prefix, p.set_by, toString(p.set_at)), protected_prefixes)"
        " AS prefixes, version > 7 AS rewritten FROM loom.document_rules FINAL"
    )
    assert await living_steps.scrub_rules("acme", ["ada"], ch=ch) == 1  # type: ignore[arg-type]
    assert await ch.query_all(read) == [
        {
            "org": "acme",
            "namespace": "docs",
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "document_repo": "r1",
            "document_repo_ref": "",
            "document_auto_anchors": 0,
            "auto_anchors_set_by": "",
            "auto_anchors_set_at": datetime(2026, 1, 5, 12, 0, 0, 123000),
            "auto_anchors_channel": "",
            "document_review": "agent_drafts",
            "review_set_by": "",
            "review_set_at": datetime(2026, 1, 5, 12, 0, 0, 123000),
            "review_channel": "",
            "updated_by": "human:bo",
            "updated_at": datetime(2026, 1, 6, 8, 0),
            "prefixes": [
                ["policies/", "", "2026-01-05 12:00:00.123"],
                ["drafts/", "human:bo", "2026-01-06 08:00:00.000"],
            ],
            "rewritten": 1,
        }
    ]
    assert await living_steps.scrub_rules("acme", ["ada"], ch=ch) == 0  # type: ignore[arg-type]


async def test_a_namespaces_erasure_deletes_its_rows(ch: KeptCH) -> None:
    await document_anchors.insert([_anchor("a1")], ch=ch)  # type: ignore[arg-type]
    await document_parses.insert([_record()], ch=ch)  # type: ignore[arg-type]
    deleted, scrubbed = await living_steps.delete_by_namespace("acme", "docs", ch=ch)  # type: ignore[arg-type]
    assert (deleted, scrubbed) == (2, set())
    assert (
        await living_steps.count_before(
            "acme",
            "namespace",
            "docs",
            spellings=[],
            verified_at=datetime(2100, 1, 1),
            ch=ch,  # type: ignore[arg-type]
        )
        == 0
    )


async def test_re_verify_keeps_what_a_namespace_wrote_since_the_census(ch: KeptCH) -> None:
    """A namespace written again after an erasure that missed these tables: the repair
    deletes what is older than the census and keeps the documents written since, and of
    a key written on both sides of it the newer version."""
    cut = datetime(2026, 1, 5, 12, 0)
    before = version_ns(cut - timedelta(hours=1))
    after = version_ns(cut + timedelta(hours=1))
    await document_anchors.insert(  # type: ignore[arg-type]
        [
            _anchor("a1", version=before),
            _anchor("a1", version=after, state="missing"),
            _anchor("b1", version=after),
            _anchor("c1", version=before),
        ],
        ch=ch,
    )
    await document_parses.insert(  # type: ignore[arg-type]
        [
            {**_record("doc://erased.md"), "version": before},
            {**_record("doc://since.md"), "version": after},
        ],
        ch=ch,
    )
    left = await hygiene._living_documents_left(
        ch, {"org": "acme", "id": "e1"}, "namespace", "docs", [], cut, resume=True
    )
    assert left == 0
    anchors = await ch.query_all("SELECT anchor_key, state FROM loom.document_anchors ORDER BY ALL")
    assert anchors == [
        {"anchor_key": "a1", "state": "missing"},
        {"anchor_key": "b1", "state": "fresh"},
    ]
    parses = await ch.query_all("SELECT source_uri FROM loom.document_parses")
    assert parses == [{"source_uri": "doc://since.md"}]


async def test_re_verify_keeps_what_was_written_since_a_users_census(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user erased by a build that missed these tables: each key holding a version of
    theirs from before the census loses every version from before it, another writer's
    older one included, and keeps what anyone wrote since; a key only someone else wrote
    stays. The pages resting on what goes (none here) are queued to settle first, then
    the documents touched are queued to settle and parse again."""
    focused: list[Any] = []

    async def focus(
        org: str, *, documents: Any, live_only: bool = False, settle: bool = False
    ) -> None:
        focused.append((org, list(documents), live_only, settle))

    monkeypatch.setattr(anchor_reconcile, "focus", focus)
    cut = datetime(2026, 1, 5, 12, 0)
    before = version_ns(cut - timedelta(hours=1))
    after = version_ns(cut + timedelta(hours=1))
    await document_anchors.insert(  # type: ignore[arg-type]
        [
            _anchor("a1", user_id="alice", version=before),
            _anchor("a1", user_id="bob", version=after, state="missing"),
            _anchor("b1", user_id="alice", version=after),
            _anchor("c1", user_id="bob", version=before - 1),
            _anchor("c1", user_id="alice", version=before),
            _anchor("d1", user_id="bob", version=before),
        ],
        ch=ch,
    )
    await document_parses.insert(  # type: ignore[arg-type]
        [
            {**_record("doc://erased.md", "alice"), "version": before},
            {**_record("doc://since.md", "alice"), "version": after},
        ],
        ch=ch,
    )
    left = await hygiene._living_documents_left(
        ch, {"org": "acme", "id": "e1"}, "user_id", "alice", ["alice"], cut, resume=True
    )
    assert left == 0
    anchors = await ch.query_all(
        "SELECT anchor_key, user_id, state FROM loom.document_anchors ORDER BY ALL"
    )
    assert anchors == [
        {"anchor_key": "a1", "user_id": "bob", "state": "missing"},
        {"anchor_key": "b1", "user_id": "alice", "state": "fresh"},
        {"anchor_key": "d1", "user_id": "bob", "state": "fresh"},
    ]
    parses = await ch.query_all("SELECT source_uri FROM loom.document_parses")
    assert parses == [{"source_uri": "doc://since.md"}]
    touched = [("docs", "doc://erased.md"), ("docs", "doc://guide.md")]
    assert focused == [("acme", [], True, True), ("acme", touched, True, True)]


async def test_a_users_erasure_blanks_each_of_their_names_in_the_anchor_rules(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each rewritten column reads the stored row, not a column the same rewrite blanks:
    the agent and session go with the user's id, the client with the setter's name.
    Another user's row loses only the user's name as its setter. The setters are stamped
    as a write stamps them, from a token whose subject keeps its case: a namespace's
    rules by `namespace.register`, a repository's switch by `code.repo.set_documents`."""
    from server.knowledge.app import document_rules
    from server.memory.app import provenance

    def stamped(actor: str) -> str:
        monkeypatch.setattr(provenance, "acting_actor", lambda: actor)
        return document_rules.review_setter()

    monkeypatch.setattr(provenance, "writer_actor", lambda: "human:Alice")
    person, account = stamped("human:Alice"), stamped("process:ALICE")
    rows = [
        {
            "org": "acme",
            "namespace": namespace,
            "agent": "agent:bot",
            "user_id": user,
            "session_id": "s1",
            "auto_anchors_set_by": account,
            "auto_anchors_channel": "cli",
            "updated_by": updated_by,
            "version": 1,
        }
        for namespace, user, updated_by in (("docs", "Alice", person), ("ops", "bob", "human:bob"))
    ]
    await ch.insert("loom.document_rules", rows)
    options = repo_documents.Options(
        auto_anchors=False,
        auto_anchors_set_by=provenance.setter_actor(),
        auto_anchors_channel="cli",
    )
    await ch.insert(
        "loom.code_index_state",
        [
            {
                "org": "acme",
                "namespace": "acme-billing",
                "state_key": repo_documents.STATE_KEY,
                "state_value": "on",
                "detail": options.detail(),
                "version": 1,
            }
        ],
    )
    await living_steps.delete_by_user("acme", ["alice"], ch=ch)  # type: ignore[arg-type]
    names = "agent, user_id, session_id, auto_anchors_set_by, auto_anchors_channel, updated_by"
    left = await ch.query_all(
        f"SELECT namespace, {names} FROM loom.document_rules FINAL ORDER BY namespace"
    )
    assert left == [
        {
            "namespace": "docs",
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "auto_anchors_set_by": "",
            "auto_anchors_channel": "",
            "updated_by": "",
        },
        {
            "namespace": "ops",
            "agent": "agent:bot",
            "user_id": "bob",
            "session_id": "s1",
            "auto_anchors_set_by": "",
            "auto_anchors_channel": "",
            "updated_by": "human:bob",
        },
    ]
    (repo,) = await ch.query_all("SELECT detail FROM loom.code_index_state FINAL")
    scrubbed = repo_documents.parse(repo["detail"])
    assert scrubbed == dataclasses.replace(options, auto_anchors_set_by="", auto_anchors_channel="")


async def test_a_repositorys_open_marks_are_read_page_after_page(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_marks, "_REPO_OPEN_PAGE", 2)

    def mark(namespace: str, uri: str, repo_id: str, **fields: Any) -> dict[str, Any]:
        return {
            "org": "acme",
            "namespace": namespace,
            "source_uri": uri,
            "section_key": "s1",
            "cause": "code",
            "mark_id": "6f1c3a4e-1b2c-4d5e-8f90-123456789abc",
            "repo_ids": [repo_id],
            "worst_state": "changed",
            "opened_at": AT,
            "changed_at": AT,
            "version": 1,
            **fields,
        }

    await ch.insert(
        document_marks.OPEN,
        [
            mark("docs", "doc://a.md", "r1"),
            mark("docs", "doc://b.md", "r1"),
            mark("ops", "doc://c.md", "r1"),
            mark("ops", "doc://d.md", "r2"),
            mark("ops", "doc://e.md", "r1", tombstoned_at=AT),
        ],
    )
    pages = [p async for p in document_marks.open_key_pages("acme", "r1", ch=ch)]  # type: ignore[arg-type]
    assert pages == [[("docs", "doc://a.md"), ("docs", "doc://b.md")], [("ops", "doc://c.md")]]


async def test_tracking_sections_are_aggregated_live_resolved_and_unmuted(ch: KeptCH) -> None:
    """Q-A4: one row per section that tracks code, from live, resolved, followed, not
    muted anchors resolved at least once; a tombstoned newest version hides its older
    live one before the grouping."""
    await document_anchors.insert(  # type: ignore[arg-type]
        [
            _anchor("a1"),
            _anchor("a2", qualified_name="Invoice.total", repo_id="9876543210"),
            _anchor("b1", section_key="notes", section_path=["Guide", "Notes"], tracks=0),
            _anchor("c1", section_key="pending", qualified_name="*"),  # never resolved
            _anchor("d1", section_key="muted", muted_at=AT),
            _anchor("e1", section_key="refused", resolvable=0),
            _anchor("f1", section_key="gone", version=1),
            _anchor("f1", section_key="gone", version=2, tombstoned_at=AT),
            _anchor("g1", section_key="other", code_namespace="acme-other"),
        ],
        ch=ch,
    )
    docs = [("docs", "doc://guide.md")]
    found = await document_anchors.tracking_of("acme", ["acme-billing"], docs, ch=ch)  # type: ignore[arg-type]
    (row,) = found[("docs", "doc://guide.md")]
    assert (row["section_key"], list(row["section_path"])) == ("billing", ["Guide", "Billing"])
    assert sorted(row["repo_ids"]) == ["0123456789", "9876543210"]
    assert list(row["code_namespaces"]) == ["acme-billing"]
    assert await document_anchors.tracking_of("acme", [], docs, ch=ch) == {}  # type: ignore[arg-type]


async def test_the_open_marks_of_a_page_come_with_their_stored_flags(ch: KeptCH) -> None:
    """Q-M1: a page's open marks by document, each with its stored worst state and
    flags; a closed mark's tombstone hides it."""

    def raised(key: str, uri: str = "doc://guide.md") -> marks.Mark:
        change = marks.PartChange(
            key="p1",
            kind="symbol",
            channel="inline",
            declared="#charge",
            state="changed",
            change_kind="body",
            commit=HEAD,
            author="ada",
            place=None,
            was=None,
            repo_id="0123456789",
            code_namespace="acme-billing",
        )
        out = marks.raise_parts(
            None,
            [change],
            namespace="docs",
            source_uri=uri,
            cause="code",
            section_key=key,
            section_path=("Guide", key),
            section_sha256="h",
            at=AT,
            mark_id=marks.episode_id("acme", "docs", uri, key, "code", marks.opened_by(change)),
        )
        assert out is not None
        return out

    w = DocRow("acme", DocIdentity("writer", "ada", "s1"), "user:ada", {}, 1)
    kept, closed = raised("billing"), raised("notes")
    shut = marks.close_parts(
        closed, {"p1"}, marks.Close("text_changed", "user:ada", "person", "", AT)
    )
    assert shut is not None
    rows = [
        document_marks.open_row(kept, w),
        document_marks.open_row(closed, w),
        document_marks.open_row(shut, w._replace(version=2)),
        document_marks.open_row(raised("billing", "doc://other.md"), w),
    ]
    await document_marks.insert(document_marks.OPEN, rows, ch=ch)  # type: ignore[arg-type]
    found = await document_marks.open_reads("acme", [("docs", "doc://guide.md")], ch=ch)  # type: ignore[arg-type]
    (read,) = found[("docs", "doc://guide.md")]
    assert read.mark.mark_id == kept.mark_id and read.mark.parts == kept.parts
    assert (read.worst_state, read.demotes, read.sorts_last) == ("changed", True, False)


async def test_a_decision_scrub_rewrites_open_closed_and_episode_rows(ch: KeptCH) -> None:
    """The erasure's decision scrub on real SQL: the mark tables' page read finds a page
    whose decision parts name an erased address, and the rewrite keys that part
    `erased:<i>` in the open row (a tombstoned one keeps its tombstone) and the episode,
    leaving the part naming another namespace's decision as it was."""
    erased, kept = "docs/decision:00112233445566ff", "team-arch/decision:8899aabbccddeeff"

    def change(key: str) -> marks.PartChange:
        return marks.PartChange(
            key=key,
            kind="decision",
            channel="frontmatter",
            declared="",
            state="revised",
            change_kind="",
            commit="",
            author="",
            place=None,
            was=None,
        )

    def raised(uri: str) -> marks.Mark:
        out = marks.raise_parts(
            None,
            [change(kept), change(erased)],
            namespace="notes",
            source_uri=uri,
            cause="decision",
            section_key="",
            section_path=(),
            section_sha256="",
            at=AT,
            mark_id=marks.episode_id("acme", "notes", uri, "", "decision", erased),
        )
        assert out is not None
        return out

    w = DocRow("acme", DocIdentity("writer", "ada", "s1"), "user:ada", {}, 1)
    live, gone = raised("doc://live.md"), raised("doc://gone.md")
    shut = marks.close_parts(
        gone, {erased, kept}, marks.Close("decision_gone", "worker", "worker", "worker", AT)
    )
    assert shut is not None
    await document_marks.insert(  # type: ignore[arg-type]
        document_marks.OPEN,
        [document_marks.open_row(live, w), document_marks.open_row(shut, w)],
        ch=ch,
    )
    await document_marks.insert(  # type: ignore[arg-type]
        document_marks.EPISODES, [document_marks.mark_row(live, w)], ch=ch
    )
    pages = await living_steps._marked_pages(ch, "acme", ["docs"])  # type: ignore[arg-type]
    assert pages == {("notes", "doc://live.md"), ("notes", "doc://gone.md")}
    assert await living_steps._marked_pages(ch, "acme", ["team"]) == set()  # type: ignore[arg-type]
    n = await living_steps.scrub_decision_addresses("acme", pages, [erased], ch=ch)  # type: ignore[arg-type]
    assert n == 3
    for table in (document_marks.OPEN, document_marks.EPISODES):
        rows = await ch.query_all(
            f"SELECT source_uri, parts, tombstoned_at IS NOT NULL AS shut FROM {table} FINAL"
            if table == document_marks.OPEN
            else f"SELECT source_uri, parts, 0 AS shut FROM {table} FINAL"
        )
        for row in rows:
            keys = [p["key"] for p in marks.decode_parts(row["parts"])]
            assert keys == [kept, "erased:1"], (table, row)
            assert bool(row["shut"]) == (row["source_uri"] == "doc://gone.md")


async def test_the_settles_episode_read_takes_every_episode_of_a_page(ch: KeptCH) -> None:
    """The settle's `decision` episode read on real SQL: every episode of a page, however
    many, and with needles only those whose newest version names one. A defect it fails
    on: a per-page cap that leaves a page's older episodes naming a decision that holds
    no row after a settle."""
    erased, kept, uri = "docs/decision:00112233445566ff", "docs/decision:8899aabbccddeeff", "p.md"

    def episode(key: str, at: datetime, version: int = 1) -> dict[str, Any]:
        change = marks.PartChange(
            key=key,
            kind="decision",
            channel="frontmatter",
            declared="",
            state="revised",
            change_kind="",
            commit="",
            author="",
            place=None,
            was=None,
        )
        mark = marks.raise_parts(
            None,
            [change],
            namespace="notes",
            source_uri=uri,
            cause="decision",
            section_key="",
            section_path=(),
            section_sha256="",
            at=at,
            mark_id=marks.episode_id("acme", "notes", uri, "", "decision", f"{key}@{at}"),
        )
        assert mark is not None
        w = DocRow("acme", DocIdentity("writer", "ada", "s1"), "user:ada", {}, version)
        return dict(document_marks.mark_row(mark, w))

    oldest = episode(erased, AT - timedelta(days=30))
    later = episode(erased, AT - timedelta(days=20))
    scrubbed = later | {"parts": later["parts"].replace(erased, "erased:0"), "version": 2}
    newer = episode(kept, AT)
    await document_marks.insert(document_marks.EPISODES, [oldest, later, scrubbed, newer], ch=ch)  # type: ignore[arg-type]
    copies = 250  # newer episodes than any per-page cap would keep before `oldest`
    await ch.execute(
        f"INSERT INTO {document_marks.EPISODES} SELECT e.* REPLACE (generateUUIDv4(c.number)"
        f" AS mark_id) FROM {document_marks.EPISODES} AS e, numbers({copies}) AS c"
        " WHERE e.mark_id = {id:UUID}",
        {"id": newer["mark_id"]},
    )
    page = ("notes", uri)
    found = await document_marks.decision_episodes("acme", [page], ch=ch)  # type: ignore[arg-type]
    assert len(found[page]) == copies + 3
    named = await document_marks.decision_episodes(  # type: ignore[arg-type]
        "acme", [page], needles=[json.dumps(erased)], ch=ch
    )
    assert [r["mark_id"] for r in named[page]] == [oldest["mark_id"]]


async def test_the_section_index_of_a_page_reads_live_records(ch: KeptCH) -> None:
    """Q-P3: a page's live records with what decides their currency, their scope and
    their sections; a tombstoned record and a document with none are absent."""
    gone = {**_record("doc://gone.md"), "tombstoned_at": AT, "version": 10**18}
    await document_parses.insert([_record(), gone], ch=ch)  # type: ignore[arg-type,list-item]
    keys = [("docs", "doc://guide.md"), ("docs", "doc://gone.md"), ("docs", "doc://none.md")]
    found = await document_parses.section_index("acme", keys, ch=ch)  # type: ignore[arg-type]
    assert list(found) == [("docs", "doc://guide.md")]
    record = _record()
    row = found[("docs", "doc://guide.md")]
    assert (row["content_sha256"], row["doc_version"], row["repo_ids"]) == (
        record["content_sha256"],
        record["doc_version"],
        record["repo_ids"],
    )
    assert (row["scope_via"], row["scope_ref"]) == (record["scope_via"], record["scope_ref"])
    assert row["sections"] == record["sections"]
    assert "fm_links" not in row and "link_warnings" not in row


async def test_the_section_index_of_a_get_reads_its_frontmatter_links(ch: KeptCH) -> None:
    """A get's record carries its frontmatter links and link warnings, as stored."""
    links = [("decisions", "code-shop/decision:" + "a" * 16), ("replaces", "docs/old.md")]
    warned = '[{"code":"unknown","key":"decisions","declared":"decision:x","detail":""}]'
    record = {**_record(), "fm_links": links, "link_warnings": warned}
    await document_parses.insert([record], ch=ch)  # type: ignore[arg-type,list-item]
    key = ("docs", "doc://guide.md")
    row = (await document_parses.section_index("acme", [key], links=True, ch=ch))[key]  # type: ignore[arg-type]
    assert (row["fm_links"], row["link_warnings"]) == (links, warned)
    assert row["sections"] == record["sections"]


async def test_a_user_erasure_finds_the_pages_whose_rests_on_edges_it_deletes(
    ch: KeptCH,
) -> None:
    """The user step's resting-page read on real SQL: a rests_on edge the user wrote and
    one naming a decision of the user, under any case of their id, before the cut; not
    another writer's edge, a derived_from edge or a version written since."""
    from server.knowledge.store import document_links

    cut = datetime(2026, 1, 5, 12, 0)

    def edge(uri: str, *, kind: str = "rests_on", at: datetime = AT, **kw: Any) -> Any:
        row = document_links.link_row(
            org="acme",
            namespace="notes",
            source_uri=uri,
            kind=kind,
            edge_id=f"00000000-0000-4000-8000-{len(uri):012d}",
            declared_by="frontmatter",
            target_namespace="team-arch",
            target_uri="decision:8899aabbccddeeff",
            target_key=1,
            **kw,
        )
        return {**row, "version": version_ns(at - timedelta(days=1))}

    await document_links.insert(  # type: ignore[arg-type]
        [
            edge("doc://by.md", user_id="Ada"),
            edge("doc://naming-it.md", target_user_id="ada"),
            edge("doc://others.md", user_id="bo", target_user_id="bo"),
            edge("doc://derived-x.md", kind="derived_from", user_id="ada"),
            edge("doc://written-since.md", user_id="ada", at=cut + timedelta(days=2)),
        ],
        ch=ch,
    )
    found = await living_steps.resting_pages_by_user("acme", ["ada"], before=cut, ch=ch)  # type: ignore[arg-type]
    assert found == {("notes", "doc://by.md"), ("notes", "doc://naming-it.md")}
