"""Decision marks and `rests_on` links on a live server, from rows seeded as the write
path that links decisions writes them: a stale list narrowed by cause, a
repository's stale list holding its own document marked only by a decision, and a list
of the documents resting on one decision; every read of a marked document answers,
naming a decision's key, text and change only to a reader of it, and a get serves the
document's Rests on list with each decision's scenario and stage, and none from a parse
record of another text; a revision that removes the whole `decisions` key ends the
document's `rests_on` edges and closes its decision parts, and one whose frontmatter
cannot be read keeps them; a move carries the edges and the mark, and a restore brings
back the edges its delete ended; the tombstone purge and both erasures reach `rests_on`
rows.

A defect these fail on: a `cause` filter that keeps another cause's marks, a `repo`
filter that reads no namespace holding only a decision mark (a decision part names no
repository), a `rests_on` filter that lists a document resting on another decision, a
read that refuses a `decision` cause or a `decision` part, a part or a hit naming a
decision its reader cannot read, a note or a Rests on entry without the text of one it
can, a Rests on list served from a record of another text, a revision that leaves a
`rests_on` edge live for a document that no longer names a decision, or ends one on a
frontmatter it cannot read, a move or a delete and restore that leaves an open decision
mark with no live edge, and a keyed statement whose bound enum type cannot hold
`rests_on` (a purge or an erasure that fails or leaves the row).

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import sys
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.datetimes import naive_utc_now_ms  # noqa: E402
from server.core.tombstone_purge import TOMBSTONE_DAYS  # noqa: E402
from server.erasure.store import steps_living_documents as living_steps  # noqa: E402
from server.knowledge.app import anchoring, mark_writes  # noqa: E402
from server.knowledge.app.mark_writes import MarkWrites, WavePlan  # noqa: E402
from server.knowledge.domain import anchor_grammar as grammar  # noqa: E402
from server.knowledge.domain import marks  # noqa: E402
from server.knowledge.domain.document_links import target_key  # noqa: E402
from server.knowledge.domain.mark_notes import TEMPLATES  # noqa: E402
from server.knowledge.domain.marks import PartChange  # noqa: E402
from server.knowledge.domain.sections import DOCUMENT_KEY  # noqa: E402
from server.knowledge.store import document_links, document_parses, document_purge  # noqa: E402
from server.knowledge.store.document_marks import DocIdentity  # noqa: E402
from tests.integration._in_process import run  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

S, T = "kb/retries.md", "kb/billing.md"
S_TEXT = "# Retries\n\nA failed charge is retried three times, an hour apart.\n"
T_TEXT = "# Billing\n\nInvoices go out on the first of the month.\n"
D, D2 = "decision:" + "a" * 16, "decision:" + "b" * 16
ACTOR = "human:ada@example.com"


class _Loom:
    """One org, a namespace of documents and one of decisions, written as a person."""

    def __init__(self, url: str, mint: Callable[..., str]) -> None:
        self.url, self.org = url, unique_org("rests-on")
        self.ns = f"ro-{uuid.uuid4().hex[:8]}"
        self.dns = f"ro-team-{uuid.uuid4().hex[:6]}"
        self.to_ns = f"ro-to-{uuid.uuid4().hex[:6]}"  # where a move takes a document
        self.token = mint(
            org=self.org,
            namespaces=[self.ns, self.to_ns],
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

    def write(self, uri: str, text: str) -> dict[str, Any]:
        return self.post("knowledge.upsert", {"source_uri": uri, "content": text})

    def listed(self, **fields: Any) -> list[str]:
        rows = self.post("knowledge.list", {"limit": 50, **fields})["rows"]
        return sorted(r["source_uri"] for r in rows)

    def address(self, key: str) -> str:
        return f"{self.dns}/{key}"


@pytest.fixture
def loom(control_plane_url: str, mint_test_token: Callable[..., str]) -> _Loom:
    return _Loom(control_plane_url, mint_test_token)


def _identity(ch: Any, loom: _Loom, uri: str, ns: str = "") -> DocIdentity:
    (row,) = ch.query(
        "SELECT agent, user_id, session_id FROM loom.documents FINAL WHERE org = {o:String}"
        " AND namespace = {n:String} AND source_uri = {u:String} AND superseded_at IS NULL",
        parameters={"o": loom.org, "n": ns or loom.ns, "u": uri},
    ).result_rows
    return DocIdentity(*row)


def _part(loom: _Loom, key: str) -> PartChange:
    return PartChange(
        key=loom.address(key),
        kind="decision",
        channel="frontmatter",
        declared="",
        state="revised",
        change_kind="revised",
        commit="",
        author="",
        place=None,
        was=None,
        revision_used=1,
        revision_now=2,
        changed_at=marks.iso(naive_utc_now_ms()),
    )


def _code_part() -> PartChange:
    return PartChange(
        key="file:src/billing.py",
        kind="file",
        channel="frontmatter",
        declared="src/billing.py",
        state="changed",
        change_kind="body",
        commit="c" * 40,
        author="ada",
        place=None,
        was=None,
        repo_id="0123456789",
        code_namespace="acme-billing",
    )


def _mark(loom: _Loom, uri: str, cause: marks.Cause, part: PartChange) -> marks.Mark:
    out = marks.raise_parts(
        None,
        [part],
        namespace=loom.ns,
        source_uri=uri,
        cause=cause,
        section_key=DOCUMENT_KEY,
        section_path=(),
        section_sha256="",
        at=naive_utc_now_ms(),
        mark_id=marks.episode_id(
            loom.org, loom.ns, uri, DOCUMENT_KEY, cause, marks.opened_by(part)
        ),
    )
    assert out is not None
    return out


def _edge(org: str, ns: str, uri: str, dns: str, key: str, **over: Any) -> document_links.LinkRow:
    fields: dict[str, Any] = {
        "org": org,
        "namespace": ns,
        "source_uri": uri,
        "kind": "rests_on",
        "edge_id": str(uuid.uuid4()),
        "declared_by": "frontmatter",
        "target_namespace": dns,
        "target_uri": key,
        "target_key": target_key(org, dns, key),
        "target_user_id": "-",
        "target_revision": 1,
        "target_sha256": "0" * 64,
        "target_revision_now": 2,
    }
    return document_links.link_row(**(fields | over))


async def _seed(loom: _Loom, by_uri: dict[str, DocIdentity], *rows: Any) -> None:
    """Writes each (uri, mark) as a new open mark and each edge, as the links write path does."""
    written = MarkWrites()
    for row in rows:
        if isinstance(row, tuple):
            uri, mark = row
            written.add(loom.org, by_uri[uri], before=None, after=mark, actor=ACTOR)
    await mark_writes.write_wave(WavePlan(marks=written), at=naive_utc_now_ms())
    await document_links.insert([r for r in rows if not isinstance(r, tuple)])


def _live_edges(ch: Any, loom: _Loom, uri: str, ns: str = "") -> list[dict[str, Any]]:
    """The document's live rests_on edges, each as its newest version."""
    out = ch.query(
        "SELECT agent, user_id, target_namespace, target_uri FROM loom.document_links FINAL"
        " WHERE org = {o:String} AND namespace = {n:String} AND source_uri = {u:String}"
        " AND kind = 'rests_on' AND tombstoned_at IS NULL",
        parameters={"o": loom.org, "n": ns or loom.ns, "u": uri},
    )
    return [dict(zip(out.column_names, r, strict=True)) for r in out.result_rows]


def _live_rests_on(ch: Any, loom: _Loom, uri: str) -> int:
    return len(_live_edges(ch, loom, uri))


def _marked(loom: _Loom, ch: Any) -> None:
    """S rests on D2 and holds a decision mark for it; T holds a code mark."""
    loom.write(S, S_TEXT)
    loom.write(T, T_TEXT)
    ids = {uri: _identity(ch, loom, uri) for uri in (S, T)}
    edge = _edge(loom.org, loom.ns, S, loom.dns, D2)
    decision = (S, _mark(loom, S, "decision", _part(loom, D2)))
    code = (T, _mark(loom, T, "code", _code_part()))
    run(lambda: _seed(loom, ids, decision, code, edge))


def test_list_filters_by_cause_and_rests_on(loom: _Loom, ch_client: Any) -> None:
    _marked(loom, ch_client)
    assert loom.listed(stale=True, cause="decision") == [S]
    assert loom.listed(stale=True, cause="code") == [T]
    assert loom.listed(stale=True) == sorted([S, T])
    assert loom.listed(rests_on=loom.address(D2)) == [S]
    assert loom.listed(rests_on=f"memory:{loom.address(D2)}") == [S]
    assert loom.listed(rests_on=loom.address(D)) == []
    refused = loom.post("knowledge.list", {"cause": "decision"}, status=422)
    assert refused["detail"]["reason"] == "cause_needs_stale"


def test_a_repository_stale_list_keeps_its_document_marked_only_by_a_decision(
    loom: _Loom, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list runs in process: the repository is registered in this process alone."""
    from server.code.domain.index import repo_documents, repos
    from server.code.domain.index.remote import repo_tag
    from server.knowledge.api.models_knowledge import KnowledgeListInput
    from server.knowledge.app.document_reads import handle_knowledge_list
    from server.settings import settings
    from tests.unit.principals import acting_as, principal

    tag = uuid.uuid4().hex[:6]
    remote, trunk = f"https://github.com/acme/handbook-{tag}.git", f"code-handbook-{tag}"
    rid = repo_tag(remote).removeprefix("repo:")
    uri = repo_documents.address(rid, "docs/retries.md")
    loom.write(uri, S_TEXT)
    ids = {uri: _identity(ch_client, loom, uri)}
    run(lambda: _seed(loom, ids, (uri, _mark(loom, uri, "decision", _part(loom, D)))))

    cfg = repos.RepoConfig(
        org=loom.org,
        namespace=trunk,
        repo=f"acme/handbook-{tag}",
        git_dir="",
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    reader = principal("writer", org=loom.org, namespaces=(loom.ns, trunk), service_account=False)

    async def listed(cause: Any) -> list[str]:
        inp = KnowledgeListInput(
            org=loom.org, namespace=loom.ns, stale=True, repo=rid, cause=cause, limit=50
        )
        with acting_as(reader):
            return [r.source_uri for r in (await handle_knowledge_list(inp)).rows]

    repos.set_registry_repos([cfg], frozenset())
    try:
        assert run(lambda: listed("decision")) == [uri]
        assert run(lambda: listed("code")) == []
    finally:
        repos.set_registry_repos([], frozenset())


def test_reader_build_serves_decision_rows_while_nothing_writes_them(
    loom: _Loom, ch_client: Any
) -> None:
    _marked(loom, ch_client)
    (mark,) = loom.post("knowledge.get", {"source_uri": S})["stale_sections"]
    assert (mark["cause"], mark["trust"], mark["section"]) == ("decision", "possibly_stale", "")
    assert [p["kind"] for p in mark["parts"]] == ["decision"]
    # no decision is held at D2: the change is named to no one, and neither is its key
    (part,) = mark["parts"]
    assert mark["change_readable"] is False and part.get("change_kind", "") == ""
    assert part["key"].startswith("hidden:") and part["decision"]["readable"] is False
    assert D2 not in str(mark)
    assert mark["cannot_check_note"] == TEMPLATES["cannot_check.decision"]
    unreadable = TEMPLATES["hit.decision_unreadable"]
    assert f" ({mark['note']})" == unreadable
    (row,) = loom.post("knowledge.list", {"stale": True, "cause": "decision"})["rows"]
    assert [m["cause"] for m in row["marks"]] == ["decision"]
    (doc,) = loom.post("knowledge.inspect", {"source_uri": S})["listed"]
    assert [m["cause"] for m in doc["stale_history"]] == ["decision"]
    hits = loom.post("knowledge.search", {"query": "failed charge retried an hour apart"})
    assert {h["stale_note"] for h in hits["results"] if h["source_uri"] == S} == {unreadable}


def _later_build(loom: _Loom, ch: Any) -> None:
    """S names D, with the rows the build that links decisions writes for it: a version-7
    record holding a `decisions` pair, the edge and the mark."""
    loom.write(S, f"---\ndecisions:\n  - {loom.address(D)}\n---\n{S_TEXT}")
    ids = {S: _identity(ch, loom, S)}

    async def later_build() -> None:
        rec = (await document_parses.records(loom.org, loom.ns, [S]))[S]
        names = [s for s in rec["properties_skipped"] if not s.startswith("decisions:")]
        pairs = [*rec["fm_links"], ("decisions", loom.address(D))]
        newer = rec | {
            "parse_version": 7,
            "properties_skipped": names,
            "fm_links": pairs,
            "version": rec["version"] + 1,
        }
        await document_parses.insert([newer])
        mark = (S, _mark(loom, S, "decision", _part(loom, D)))
        await _seed(loom, ids, mark, _edge(loom.org, loom.ns, S, loom.dns, D))

    run(later_build)
    assert _live_rests_on(ch, loom, S) == 1


def test_a_revision_here_that_removes_decisions_leaves_no_live_edge(
    loom: _Loom, ch_client: Any
) -> None:
    _later_build(loom, ch_client)
    out = loom.write(S, S_TEXT)
    assert [m["cause"] for m in out["marks_cleared"]] == ["decision"]
    assert _live_rests_on(ch_client, loom, S) == 0
    (doc,) = loom.post("knowledge.inspect", {"source_uri": S})["listed"]
    (episode,) = doc["stale_history"]
    assert episode["closed"]["how"] == "decision_dropped"
    rec = run(lambda: document_parses.records(loom.org, loom.ns, [S]))[S]
    assert rec["parse_version"] == grammar.PARSE_VERSION
    assert not anchoring.names_decisions(rec)
    assert all(kind != "decisions" for kind, _ in rec["fm_links"])


def test_a_revision_here_whose_frontmatter_cannot_be_read_keeps_the_edge(
    loom: _Loom, ch_client: Any
) -> None:
    _later_build(loom, ch_client)
    out = loom.write(S, f"---\ndecisions: [\n---\n{S_TEXT}")
    assert out["marks_cleared"] == []
    assert _live_rests_on(ch_client, loom, S) == 1
    (mark,) = loom.post("knowledge.get", {"source_uri": S})["stale_sections"]
    assert mark["cause"] == "decision"
    out = loom.write(S, S_TEXT)
    assert [m["cause"] for m in out["marks_cleared"]] == ["decision"]
    assert _live_rests_on(ch_client, loom, S) == 0


def test_a_move_carries_the_rests_on_edge_and_the_decision_mark(
    loom: _Loom, ch_client: Any
) -> None:
    """The moved record names D and reads current where the document went, so no build
    links D again: the edge goes with it, under the identity there, and the source's
    delete ends the one left behind."""
    _later_build(loom, ch_client)
    out = loom.post("knowledge.move", {"to_namespace": loom.to_ns, "source_uris": [S]})
    assert [r["moved"] for r in out["results"]] == [True], out
    assert _live_rests_on(ch_client, loom, S) == 0
    (edge,) = _live_edges(ch_client, loom, S, loom.to_ns)
    there = _identity(ch_client, loom, S, loom.to_ns)
    assert (edge["agent"], edge["user_id"]) == (there.agent, there.user_id)
    assert (edge["target_namespace"], edge["target_uri"]) == (loom.dns, D)
    got = loom.post("knowledge.get", {"namespace": loom.to_ns, "source_uri": S})
    (mark,) = got["stale_sections"]
    assert (mark["cause"], [p["kind"] for p in mark["parts"]]) == ("decision", ["decision"])
    assert got["rests_on"][0]["state"] == "unreadable"  # no decision is held at D


def test_a_restore_brings_back_the_rests_on_edge_its_delete_ended(
    loom: _Loom, ch_client: Any
) -> None:
    """The restore revives the record naming D, which reads current, so no build links D
    again: the edge its delete ended comes back with the decision mark."""
    _later_build(loom, ch_client)
    loom.post("knowledge.delete", {"source_uri": S})
    assert _live_rests_on(ch_client, loom, S) == 0
    assert loom.post("knowledge.restore", {"source_uri": S})["restored"]
    (edge,) = _live_edges(ch_client, loom, S)
    assert (edge["target_namespace"], edge["target_uri"]) == (loom.dns, D)
    (mark,) = loom.post("knowledge.get", {"source_uri": S})["stale_sections"]
    assert (mark["cause"], [p["kind"] for p in mark["parts"]]) == ("decision", ["decision"])


def _decide(loom: _Loom, reader: str, scenario: str, outcome: str, stage: str) -> str:
    """Records a decision in the decision namespace as `reader`; its key."""
    r = httpx.post(
        f"{loom.url}/v1/decision.record",
        json={
            "org": loom.org,
            "namespace": loom.dns,
            "agent": "ada",
            "category": "retries",
            "scenario": scenario,
            "reasoning": "Measured on the upload path.",
            "outcome": outcome,
            "stage": stage,
        },
        headers={"Authorization": f"Bearer {reader}"},
        timeout=120,
    )
    assert r.status_code == 200, r.text
    return str(r.json()["memory_key"])


def test_get_serves_rests_on_and_the_callout_note(
    loom: _Loom, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    """AC15, server half: S rests on D1, superseded by D3, and on D2, still proposed; a
    reader of the decision namespace is told each scenario, D2's stage, the PRD note and
    who made the change, on the get and on the hit."""
    reader = mint_test_token(
        org=loom.org,
        namespaces=[loom.ns, loom.dns],
        roles=["writer"],
        subject="ada@example.com",
        is_service_account=False,
    )
    loom.token = reader
    d1 = _decide(loom, reader, "Retry delay for failed charges", "Retry each hour.", "decided")
    d2 = _decide(loom, reader, "Batch invoices by region", "Batch them.", "proposed")
    d3 = _decide(loom, reader, "Backoff for failed charges", "Cap backoff at 20 s.", "decided")
    a1, a2, a3 = (loom.address(k) for k in (d1, d2, d3))
    loom.write(S, f"---\ndecisions:\n  - {a1}\n  - {a2}\n---\n{S_TEXT}")
    ids = {S: _identity(ch_client, loom, S)}
    at = naive_utc_now_ms()
    part = replace(
        _part(loom, d1),
        state="deleted",
        change_kind="superseded",
        successor=a3,
        changed_at=marks.iso(at),
    )

    async def later_build() -> None:
        rec = (await document_parses.records(loom.org, loom.ns, [S]))[S]
        names = [s for s in rec["properties_skipped"] if not s.startswith("decisions:")]
        newer = rec | {
            "parse_version": 7,
            "properties_skipped": names,
            "fm_links": [*rec["fm_links"], ("decisions", a1), ("decisions", a2)],
            "version": rec["version"] + 1,
        }
        await document_parses.insert([newer])
        edges = [_edge(loom.org, loom.ns, S, loom.dns, k) for k in (d1, d2)]
        await _seed(loom, ids, (S, _mark(loom, S, "decision", part)), *edges)

    run(later_build)
    got = loom.post("knowledge.get", {"source_uri": S})
    entries = [(e["state"], e["key"], e["scenario"], e["stage"]) for e in got["rests_on"]]
    assert entries == [
        ("changed", d1, "Retry delay for failed charges", "decided"),
        ("current", d2, "Batch invoices by region", "proposed"),
    ]
    changed = got["rests_on"][0]
    assert (changed["changed_kind"], changed["successor"]) == ("superseded", a3)
    assert changed["successor_scenario"] == "Backoff for failed charges"
    day = at.strftime("%Y-%m-%d")
    (mark,) = got["stale_sections"]
    assert mark["note"] == (
        f'Decision superseded: this document rests on "Retry delay for failed charges" ({a1}), '
        f'superseded on {day} by "Backoff for failed charges" ({a3}), which decided: "Cap '
        'backoff at 20 s."; check that this document matches it before relying on it; fix it '
        f"with knowledge.upsert: in the decisions: list of its frontmatter text, replace {a1} "
        f"with {a3}"
    )
    (decided,) = [p["decision"] for p in mark["parts"]]
    assert (decided["key"], decided["change_kind"], decided["version_now"]) == (d1, "superseded", 2)
    assert decided["changed_by"] == "ada@example.com (person)"
    assert mark["change_readable"] is True and mark["cannot_check_note"] == ""
    hits = loom.post("knowledge.search", {"query": "failed charge retried an hour apart"})
    (hit,) = [h for h in hits["results"] if h["source_uri"] == S][:1]
    assert hit["decision_changes"] == [
        {"key": a1, "kind": "superseded", "successor": a3, "readable": True}
    ]
    assert hit["use_guidance"]["freshness"]["decision"] == "changed"


def test_get_serves_the_entries_waiting_for_the_upgrade(loom: _Loom) -> None:
    """A record written while links waited for the upgrade holds a not_linked_yet warning
    per `decisions` entry and no pair: the get serves each, in frontmatter order, as
    written."""
    waiting = (loom.address(D), D2)
    loom.write(S, f"---\ndecisions:\n  - {waiting[0]}\n  - {waiting[1]}\n---\n{S_TEXT}")

    async def gate_closed_build() -> None:
        rec = (await document_parses.records(loom.org, loom.ns, [S]))[S]
        warnings = [
            {"code": "not_linked_yet", "key": "decisions", "declared": d, "detail": ""}
            for d in waiting
        ]
        newer = rec | {"link_warnings": json.dumps(warnings), "version": rec["version"] + 1}
        await document_parses.insert([newer])

    run(gate_closed_build)
    got = loom.post("knowledge.get", {"source_uri": S})
    assert [(e["state"], e["declared"], e["message"]) for e in got["rests_on"]] == [
        ("not_linked_yet", d, "Not linked yet: links start when the server upgrade finishes")
        for d in waiting
    ]


def test_get_serves_no_rests_on_list_from_a_record_of_another_text(loom: _Loom) -> None:
    """A parse record of another text than the live one lists no Rests on entries: the
    get answers `rests_on: null`, as a list row answers its properties, and still serves
    its stale list."""
    loom.write(S, f"---\ndecisions:\n  - {loom.address(D)}\n---\n{S_TEXT}")
    waiting = {"code": "not_linked_yet", "key": "decisions", "declared": loom.address(D)}

    async def record(**over: Any) -> None:
        rec = (await document_parses.records(loom.org, loom.ns, [S]))[S]
        await document_parses.insert([rec | {"version": rec["version"] + 1, **over}])

    run(lambda: record(link_warnings=json.dumps([waiting | {"detail": ""}])))
    assert len(loom.post("knowledge.get", {"source_uri": S})["rests_on"]) == 1
    run(lambda: record(content_sha256="0" * 64))
    got = loom.post("knowledge.get", {"source_uri": S})
    assert got["rests_on"] is None and got["stale_sections"] == []


def _rows(ch: Any, table: str, where: str, params: dict[str, Any]) -> int:
    return int(
        ch.query(f"SELECT count() FROM {table} WHERE {where}", parameters=params).result_rows[0][0]
    )


def test_purge_and_erasure_match_rests_on_edges(ch_client: Any) -> None:
    org = unique_org("rests-on-erase")
    ns, dns, gone = f"ro-{uuid.uuid4().hex[:8]}", f"ro-team-{uuid.uuid4().hex[:6]}", "u-gone"
    old = naive_utc_now_ms() - timedelta(days=TOMBSTONE_DAYS + 1)
    ended = _edge(org, ns, "kb/old.md", dns, D, tombstoned_at=old)
    erased_ns = _edge(org, ns, "kb/team.md", dns, D2)
    user_edge = _edge(org, ns, "kb/mine.md", f"{dns}-u", D, target_user_id=gone)
    # an ended version of the user's edge: a keyed delete binds its kind too
    user_ended = document_links.link_row(user_edge, tombstoned_at=naive_utc_now_ms())

    async def scenario() -> tuple[int, int]:
        await document_links.insert([ended, erased_ns, user_edge])
        await document_links.insert([user_ended])
        purged = 0
        for table in (document_links.TABLE, document_links.TARGETS_TABLE):
            after, n = await document_purge.purge_page(org, table, None)
            assert after is None
            purged += n
        await living_steps.delete_by_namespace(org, dns)
        n, _ = await living_steps.delete_by_user(org, [gone])
        return purged, n

    purged, by_user = run(scenario)
    assert purged == 2 and by_user >= 2
    params = {"o": org, "ns": ns}
    for table in (document_links.TABLE, document_links.TARGETS_TABLE):
        assert _rows(ch_client, table, "org = {o:String} AND namespace = {ns:String}", params) == 0
