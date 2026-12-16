"""Clearing a marked section, in process on a repository indexed here and followed by
the anchor pass: a person's confirm with the commit they read closes the mark and
anchors the section again where the code is now, and inspect's history says when it
opened and cleared, by whom, through which client and how; confirming a part whose code
went away mutes its anchor, and a later pass raises nothing on it; a confirm over a
newer change is a conflict that writes nothing of the call, and its other entries
answer `skipped`; an agent needs a note; a reader who cannot read the repository is
refused without naming it; a repository's own document takes a confirm; the outline and
history serve the mark, without the change to a reader who cannot read the repository;
code pushed alone marks a repository's own document and the commit that fixes the file
closes the mark with that commit and its author; a write that ran no effects is caught up
by the reconcile leg; a write of the marked section's text clears the mark with its
history, and a write of another section answers it as still open; and pointing a moved
file's `paths:` entry at where it went closes the mark `anchor_changed`; and an agent's
draft published after the code changed leaves the change's mark open."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration.test_living_documents_reads import (  # noqa: E402
    BILLING_PY,
    FRESH,
    ORG,
    STALE,
    _get,
    _Repo,
    as_writer,
)
from tests.integration.test_living_documents_reads import repo as repo  # noqa: E402

pytestmark = pytest.mark.asyncio

NOTE = "charge still takes the amount in cents"
PERSON = "human:it@example.com"
TWO_SECTIONS = STALE + "\n# Notes\n\nKeep amounts as integers.\n"
PATHS = "---\npaths: [src/billing.py]\n---\n# Billing\n\nTo bill a card, call it in cents.\n"
CHARGED = BILLING_PY.replace("return amount", "return amount * 100")


@contextmanager
def over_http(op: str = "knowledge.update_metadata") -> Iterator[None]:
    """In-process calls in this block run as an HTTP call of `op` does."""
    from server.observability import invocation

    with invocation.http_call({}, op):
        yield


@contextmanager
def as_agent(*namespaces: str) -> Iterator[None]:
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="ci-bot",
            org=ORG,
            namespaces=namespaces,
            roles=(Role.WRITER,),
            is_service_account=True,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def _marked(env: _Repo, text: str = STALE, code: str = CHARGED) -> tuple[str, str]:
    """A document citing `charge`, then a commit that writes `code` (by default, a change
    of its body), followed: (uri, the commit)."""
    uri = f"doc://clearing-{env.rid}-{len(text)}.md"
    await env.write(uri, text, title="Billing")
    changed = await env.commit({"src/billing.py": code})
    await env.follow()
    return uri, changed


async def _confirm(env: _Repo, uri: str, *entries: tuple[str, str], **fields: Any) -> Any:
    """`knowledge.update_metadata` confirming each (section, seen commit) of `entries`."""
    from server.knowledge.api.models_anchors import ConfirmIn
    from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
    from server.knowledge.app.writes import handle_knowledge_update_metadata

    fields.setdefault("namespace", env.ns)
    return await handle_knowledge_update_metadata(
        KnowledgeUpdateMetadataInput(
            org=ORG,
            source_uri=uri,
            confirm=[ConfirmIn(section=sec, seen_commit=seen) for sec, seen in entries],
            **fields,
        )
    )


async def _anchor(env: _Repo, uri: str) -> dict[str, Any]:
    """The document's one live anchor row, as stored."""
    from server.knowledge.store import document_anchors

    found = await document_anchors.for_documents(
        ORG, env.ns, [uri], code_namespaces=[env.trunk, ""], with_tombstones=False
    )
    (row,) = found[uri]
    return dict(row)


async def _upsert(env: _Repo, uri: str, text: str, **fields: Any) -> Any:
    """`text` written to `uri` (in the documents' namespace unless `namespace` says
    otherwise) as a writer of that namespace and the trunk, over HTTP."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    fields.setdefault("tags", [f"repo:{env.rid}"])
    fields.setdefault("namespace", env.ns)
    with as_writer(env.ns, env.trunk), over_http():
        return await handle_knowledge_upsert(
            KnowledgeUpsertInput(org=ORG, source_uri=uri, content=text, **fields)
        )


async def _outline(env: _Repo, uri: str, *namespaces: str) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeOutlineInput
    from server.knowledge.app.document_reads import handle_knowledge_outline

    with as_writer(*namespaces):
        return await handle_knowledge_outline(
            KnowledgeOutlineInput(org=ORG, namespace=env.ns, source_uri=uri)
        )


async def _mirror(env: _Repo, head: str) -> None:
    """The repository documents leg at `head`, as the ingest pass runs it."""
    from server.code.app.index import repo_documents
    from server.code.app.index.pass_budget import CodeIngestResult, pass_budget
    from server.code.domain.index.repos import config_entry
    from server.code.store.index import CodeRepo

    result = CodeIngestResult()
    cfg = config_entry(ORG, env.trunk)
    await repo_documents.run(cfg, CodeRepo(), head, pass_budget(), result)
    assert not result.partial, result.resume


async def _history(env: _Repo, uri: str, *namespaces: str, ns: str = "") -> list[Any]:
    from server.knowledge.api.models_inspect import KnowledgeInspectInput
    from server.knowledge.app.inspect import handle_knowledge_inspect

    with as_writer(*namespaces):
        out = await handle_knowledge_inspect(
            KnowledgeInspectInput(org=ORG, namespace=ns or env.ns, source_uri=uri)
        )
    (doc,) = out.listed
    assert not doc.stale_history_more
    return doc.stale_history or []


async def test_a_confirm_clears_the_mark_and_history_says_who_and_how(repo: _Repo) -> None:
    """AC 14 and AC 3 as served: the confirm answers the mark it cleared, the section
    reads fresh again, its stored anchor is anchored where the code is at the commit read
    (every other column kept), and history keeps the episode with its commits, who
    cleared it, their kind and channel, and the note."""
    uri, changed = await _marked(repo)
    (mark,) = (await _get(repo, uri, repo.ns, repo.trunk)).stale_sections or []
    before = await _anchor(repo, uri)
    assert (before["state"], before["mark_id"], before["checked_commit"]) == (
        "changed",
        mark.mark_id,
        changed,
    )
    with as_writer(repo.ns, repo.trunk), over_http():
        out = await _confirm(
            repo, uri, ("Billing", changed[:12]), note=NOTE, client_channel="dashboard"
        )
    assert (out.outcome, out.written, out.conflict, out.updated) == ("updated", True, False, False)
    assert [(r.result, r.mark_id) for r in out.confirm_results] == [("cleared", mark.mark_id)]
    assert [(m.mark_id, m.section, m.parts) for m in out.marks_cleared] == [
        (mark.mark_id, "Billing", ["src/billing.py#charge"])
    ]
    assert out.marks_open == []
    assert (await _get(repo, uri, repo.ns, repo.trunk)).stale_sections == []
    after = await _anchor(repo, uri)
    assert after["version"] > before["version"]
    assert after == before | {
        "version": after["version"],
        "anchored_commit": changed,
        "anchored_path": before["path"],
        "anchored_name": before["qualified_name"],
        "anchored_hash": before["checked_hash"],
        "body_hash": before["checked_hash"],
        "sig_hash": before["checked_sig_hash"],
        "doc_blind_hash": before["checked_doc_blind_hash"],
        "own_hash": before["checked_own_hash"],
        "baseline_commit": "",
        "baseline_path": "",
        "baseline_name": "",
        "state": "fresh",
        "changed_since": "",
        "change_kind": "",
        "mark_id": "",
    }
    (episode,) = await _history(repo, uri, repo.ns, repo.trunk)
    assert (episode.mark_id, episode.first_commit, episode.latest_commit) == (
        mark.mark_id,
        changed,
        changed,
    )
    assert episode.closed is not None and episode.note == ""
    closed = episode.closed
    assert (closed.how, closed.by, closed.by_kind, closed.by_channel, closed.note) == (
        "confirmed",
        PERSON,
        "person",
        "dashboard",
        NOTE,
    )
    assert episode.since <= closed.at


async def test_confirming_a_part_whose_code_went_away_mutes_its_anchor(repo: _Repo) -> None:
    """Muting: the confirm closes the `missing` mark and mutes the stored anchor (every
    other column kept but its mark), and a later pass over the file raises nothing on
    it."""
    uri, gone = await _marked(repo, code=BILLING_PY.split("\n\n\n", 1)[1])
    (mark,) = (await _get(repo, uri, repo.ns, repo.trunk)).stale_sections or []
    before = await _anchor(repo, uri)
    assert (mark.state, before["state"], before["muted_at"]) == ("missing", "missing", None)
    with as_writer(repo.ns, repo.trunk), over_http():
        out = await _confirm(repo, uri, ("Billing", gone), note=NOTE)
    assert [(r.result, r.state) for r in out.confirm_results] == [("cleared", "missing")]
    after = await _anchor(repo, uri)
    assert after["muted_at"] is not None and after["version"] > before["version"]
    assert after == before | {
        "version": after["version"],
        "muted_at": after["muted_at"],
        "muted_by": PERSON,
        "mark_id": "",
    }
    await repo.commit({"src/billing.py": BILLING_PY.split("\n\n\n", 1)[1] + "\n# refunds\n"})
    await repo.follow()
    assert (await _get(repo, uri, repo.ns, repo.trunk)).stale_sections == []
    later = await _anchor(repo, uri)
    assert (later["muted_at"], later["muted_by"], later["mark_id"]) == (
        after["muted_at"],
        PERSON,
        "",
    )
    (episode,) = await _history(repo, uri, repo.ns, repo.trunk)
    assert episode.closed is not None and episode.closed.how == "confirmed"


async def test_an_older_seen_commit_conflicts_and_writes_nothing_of_the_call(
    repo: _Repo,
) -> None:
    """AC 14: the mark's latest commit is not the one read: the answer names it, the
    mark stays open and the call's title edit is not stored."""
    anchored = repo.head
    uri, changed = await _marked(repo)
    with as_writer(repo.ns, repo.trunk), over_http():
        out = await _confirm(repo, uri, ("Billing", anchored), note=NOTE, title="Renamed")
    assert (out.outcome, out.written, out.conflict, out.title) == (
        "conflict",
        False,
        True,
        "Billing",
    )
    ((r,),) = (out.confirm_results,)
    assert (r.result, r.latest_commit) == ("conflict", changed)
    assert out.note == (
        f"Not confirmed: Billing changed again in {changed[:12]}. Read that change first."
    )
    assert [m.section for m in out.marks_open] == ["Billing"]
    got = await _get(repo, uri, repo.ns, repo.trunk)
    assert got.title == "Billing" and len(got.stale_sections or []) == 1


async def test_an_entry_a_conflict_kept_from_clearing_answers_skipped(repo: _Repo) -> None:
    """Billing is confirmed at its latest commit and Refunds at an older one: Refunds
    answers `conflict`, Billing `skipped` (never `cleared`), and both marks stay open."""
    uri, charged = await _marked(repo, STALE + "\n" + FRESH)
    refunded = await repo.commit(
        {"src/billing.py": CHARGED.replace("return -amount", "return -amount * 100")}
    )
    await repo.follow()
    stale = (await _get(repo, uri, repo.ns, repo.trunk)).stale_sections or []
    latest = {m.section: m.latest_commit for m in stale}
    assert latest["Refunds"] == refunded
    with as_writer(repo.ns, repo.trunk), over_http():
        out = await _confirm(
            repo, uri, ("Billing", latest["Billing"]), ("Refunds", charged), note=NOTE
        )
    assert (out.outcome, out.written) == ("conflict", False)
    assert [(r.section, r.result, r.latest_commit) for r in out.confirm_results] == [
        ("Billing", "skipped", ""),
        ("Refunds", "conflict", refunded),
    ]
    assert out.marks_cleared == [] and [m.section for m in out.marks_open] == [
        "Billing",
        "Refunds",
    ]
    stale = (await _get(repo, uri, repo.ns, repo.trunk)).stale_sections or []
    assert sorted(m.section for m in stale) == ["Billing", "Refunds"]


async def test_an_agent_needs_a_note_and_its_channel_is_mcp(repo: _Repo) -> None:
    from server.core.errors import ValidationError
    from server.observability import invocation

    uri, changed = await _marked(repo)
    with as_agent(repo.ns, repo.trunk), over_http(), pytest.raises(ValidationError) as e:
        await _confirm(repo, uri, ("Billing", changed))
    assert e.value.extra["reason"] == "note_required"
    with as_agent(repo.ns, repo.trunk):
        with invocation.mcp_call({}, {}, "knowledge.update_metadata"):
            out = await _confirm(
                repo, uri, ("Billing", changed), note=NOTE, client_channel="dashboard"
            )
    assert [r.result for r in out.confirm_results] == ["cleared"]
    (episode,) = await _history(repo, uri, repo.ns, repo.trunk)
    assert episode.closed is not None
    assert (episode.closed.by_kind, episode.closed.by_channel) == ("agent", "mcp")


async def test_a_reader_who_cannot_read_the_repository_cannot_confirm(repo: _Repo) -> None:
    """AC 14 (`cannot_read_change`): refused 403 naming no repository; the mark stays."""
    from server.core.errors import AuthInsufficientError

    uri, changed = await _marked(repo)
    with as_writer(repo.ns), over_http(), pytest.raises(AuthInsufficientError) as e:
        await _confirm(repo, uri, ("Billing", changed), note=NOTE)
    assert e.value.extra["reason"] == "cannot_read_change"
    for secret in (repo.trunk, repo.rid, "billing.py", changed[:7]):
        assert secret not in str(e.value)
    assert len((await _get(repo, uri, repo.ns, repo.trunk)).stale_sections or []) == 1


async def test_a_confirm_on_a_mirrored_document_is_stored(repo: _Repo) -> None:
    """AC 13: a repository's own document refuses new text but takes a confirm, and its
    mark closes `confirmed`."""
    from server.code.domain.index.repo_documents import KIND_TAG
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    uri = f"repo-doc:{repo.rid}:docs/billing.md"
    with as_writer(repo.trunk):
        await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=ORG,
                namespace=repo.trunk,
                source_uri=uri,
                content=STALE,
                tags=[KIND_TAG, f"repo:{repo.rid}"],
            ),
            review_route="internal:repo-documents",
        )
    changed = await repo.commit({"src/billing.py": CHARGED})
    await repo.follow()
    with as_writer(repo.trunk), over_http():
        out = await _confirm(repo, uri, ("Billing", changed), note=NOTE, namespace=repo.trunk)
    assert (out.outcome, out.written) == ("updated", True)
    assert [r.result for r in out.confirm_results] == ["cleared"]
    assert [m.section for m in out.marks_cleared] == ["Billing"] and out.marks_open == []
    (episode,) = await _history(repo, uri, repo.trunk, ns=repo.trunk)
    assert episode.closed is not None and episode.closed.how == "confirmed"


async def test_code_pushed_alone_marks_and_the_later_fix_clears(repo: _Repo) -> None:
    """AC 18 and AC 13: a commit of code alone marks the repository's own document; the
    commit that fixes the file closes the mark through the mirror, and history names that
    commit and its author."""
    from server.code.api.models_repos import CodeRepoSetDocumentsInput
    from server.code.app.repo_admin import handle_code_repo_set_documents
    from server.code.domain.index import repo_documents as docs
    from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR

    await handle_code_repo_set_documents(
        CodeRepoSetDocumentsInput(org=ORG, namespace=repo.trunk, enabled=True)
    )
    uri = docs.address(repo.rid, "docs/billing.md")
    await _mirror(repo, await repo.commit({"docs/billing.md": STALE}))
    changed = await repo.commit({"src/billing.py": CHARGED})
    await _mirror(repo, changed)  # the pass checks a commit once the leg brought it
    await repo.follow()
    (episode,) = await _history(repo, uri, repo.trunk, ns=repo.trunk)
    assert (episode.section, episode.latest_commit, episode.closed) == ("Billing", changed, None)
    fixed = await repo.commit({"docs/billing.md": STALE.replace("in cents", "in whole cents")})
    await _mirror(repo, fixed)
    (episode,) = await _history(repo, uri, repo.trunk, ns=repo.trunk)
    assert episode.closed is not None
    closed = episode.closed
    assert (closed.how, closed.by, closed.by_kind, closed.by_channel) == (
        "text_changed",
        REPO_DOCUMENTS_ACTOR,
        "worker",
        "worker",
    )
    assert (closed.commit, closed.commit_author) == (fixed, "it")


async def test_an_n_minus_1_write_is_caught_up_by_the_reconcile_leg(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rolling-upgrade rule 22: a write that ran no effects, as an older build's, leaves
    the mark open; the reconcile leg parses the document again and closes the mark
    `text_changed` in the writer's name, through channel `worker`. The document is a
    file of the trunk, which a write without a principal reads."""
    from server.knowledge.app import anchor_reconcile, document_effects
    from server.knowledge.app.anchor_pass import AnchorPassResult
    from server.knowledge.app.anchoring import AnchorOutcome

    async def no_effects(ctxs: Any) -> list[AnchorOutcome]:
        return [AnchorOutcome(deferred=True) for _ in ctxs]

    uri = f"doc://reconcile-{repo.rid}.md"
    await _upsert(repo, uri, STALE, title="Billing", namespace=repo.trunk)
    await repo.commit({"src/billing.py": CHARGED})
    await repo.follow()
    with monkeypatch.context() as older_build:
        older_build.setattr(document_effects, "_wave", no_effects)
        fixed = STALE.replace("in cents", "in whole cents")
        out = await _upsert(repo, uri, fixed, title="Billing", namespace=repo.trunk)
    (episode,) = await _history(repo, uri, repo.trunk, ns=repo.trunk)
    assert episode.closed is None
    await anchor_reconcile.focus(ORG, documents=[(repo.trunk, uri)])
    result = AnchorPassResult()
    await anchor_reconcile._focused(ORG, result, until=float("inf"))
    assert not result.errors and result.cleared == 1, result
    (episode,) = await _history(repo, uri, repo.trunk, ns=repo.trunk)
    assert episode.closed is not None
    closed = episode.closed
    assert (closed.how, closed.by, closed.by_kind, closed.by_channel, closed.revision) == (
        "text_changed",
        PERSON,
        "person",
        "worker",
        out.revision,
    )


async def test_outline_and_inspect_serve_the_mark_and_its_history(repo: _Repo) -> None:
    """FR-16 and AC 10: the marked section's outline entry carries its open mark; a reader
    of the document who cannot read the repository gets it on the outline and in
    inspect's history with no commit, author or code name."""
    anchored = repo.head
    uri, changed = await _marked(repo, TWO_SECTIONS)
    out = await _outline(repo, uri, repo.ns, repo.trunk)
    by_address = {e.address: e for e in out.sections}
    billing = by_address["Billing"].mark
    assert billing is not None and billing.latest_commit == changed and billing.note
    assert by_address["Notes"].mark is None and out.document_marks == []
    hidden = {e.address: e for e in (await _outline(repo, uri, repo.ns)).sections}["Billing"]
    (episode,) = await _history(repo, uri, repo.ns)
    for served in (hidden.mark, episode):
        assert served is not None and served.mark_id == billing.mark_id
        assert not served.change_readable and served.cannot_check_note
        assert (served.first_commit, served.latest_commit, served.latest_commit_author) == (
            "",
            "",
            "",
        )
        text = served.model_dump_json()
        for secret in (changed[:7], anchored[:7], repo.trunk, "src.billing::charge"):
            assert secret not in text, secret


async def test_a_write_of_the_marked_sections_text_clears_it_with_history(repo: _Repo) -> None:
    """AC 3 and AC 13 as served: the new text of Billing closes its mark `text_changed`,
    the answer names the anchor it settled, and history says when the episode opened,
    from which commit, and who closed it, of which kind, through which client and in
    which revision."""
    uri, changed = await _marked(repo)
    (mark,) = (await _get(repo, uri, repo.ns, repo.trunk)).stale_sections or []
    out = await _upsert(repo, uri, STALE.replace("in cents", "in whole cents"), title="Billing")
    assert [(m.mark_id, m.section, m.parts) for m in out.marks_cleared] == [
        (mark.mark_id, "Billing", ["src/billing.py#charge"])
    ]
    assert out.marks_open == []
    (episode,) = await _history(repo, uri, repo.ns, repo.trunk)
    assert (episode.first_commit, episode.latest_commit) == (changed, changed)
    assert episode.closed is not None
    closed = episode.closed
    assert (closed.how, closed.by, closed.by_kind, closed.by_channel, closed.revision) == (
        "text_changed",
        PERSON,
        "person",
        "http",
        out.revision,
    )
    assert episode.since <= closed.at


async def test_a_write_of_another_section_lists_the_mark_open(repo: _Repo) -> None:
    """AC 5: the write changes only Notes: Billing's mark is answered open and nothing
    is cleared."""
    uri, _ = await _marked(repo, TWO_SECTIONS)
    out = await _upsert(
        repo, uri, TWO_SECTIONS.replace("as integers", "as whole cents"), title="Billing"
    )
    assert out.marks_cleared == []
    assert [(m.section, m.parts) for m in out.marks_open] == [
        ("Billing", ["src/billing.py#charge"])
    ]


async def test_editing_a_moved_files_paths_entry_closes_with_anchor_changed(
    repo: _Repo,
) -> None:
    """AC 16: the follow pass finds the `paths:` file moved and marks the document level;
    the writer points the entry at where the file went, and the write clears the mark,
    closed `anchor_changed` by them over HTTP."""
    uri = f"doc://paths-{repo.rid}.md"
    await repo.write(uri, PATHS, title="Billing")
    moved = await repo.commit({}, mv=("src/billing.py", "src/payments.py"))
    await repo.follow()
    (mark,) = (await _get(repo, uri, repo.ns, repo.trunk)).stale_sections or []
    assert (mark.section, mark.state, mark.latest_commit) == ("", "moved", moved)
    out = await _upsert(
        repo, uri, PATHS.replace("src/billing.py", "src/payments.py"), title="Billing"
    )
    assert [(m.mark_id, m.section, m.parts) for m in out.marks_cleared] == [
        (mark.mark_id, "", ["src/billing.py"])
    ]
    assert out.marks_open == []
    assert (await _get(repo, uri, repo.ns, repo.trunk)).stale_sections == []
    (episode,) = await _history(repo, uri, repo.ns, repo.trunk)
    assert episode.closed is not None
    closed = episode.closed
    assert (closed.how, closed.by, closed.by_channel) == ("anchor_changed", PERSON, "http")


async def _agent_upsert(env: _Repo, uri: str, text: str) -> Any:
    """`text` written to `uri` in the documents' namespace by an agent."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    with as_agent(env.ns, env.trunk):
        return await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=ORG,
                namespace=env.ns,
                source_uri=uri,
                content=text,
                title="Billing",
                tags=[f"repo:{env.rid}"],
            )
        )


async def _agent_drafts_on(env: _Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """Agent drafts on in the documents' namespace, on a server that requires sign-in
    and whose fleet runs this build."""
    from server.knowledge.app import document_rules
    from server.settings import settings

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _s: True)
    monkeypatch.setattr(document_rules, "fleet_at", fleet_at)
    with over_http():
        change = await document_rules.rules_change(
            ORG,
            document_repo=None,
            document_auto_anchors=None,
            protected_prefixes=None,
            document_review="agent_drafts",
        )
        assert change is not None
        await document_rules.set_namespace_rules(
            ORG, env.ns, change, actor="human:it@example.com", channel="http"
        )


async def test_a_drafts_publish_leaves_open_the_mark_of_a_later_change(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-123: an agent's draft edits Billing, then `charge` changes and the pass marks
    the section. The publish closes only what the draft addressed: the mark stays open,
    the same episode, and the next pass opens no other."""
    from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
    from server.knowledge.app.drafts import handle_knowledge_draft_decide

    uri = f"doc://draft-{repo.rid}.md"
    await repo.write(uri, STALE, title="Billing")
    await _agent_drafts_on(repo, monkeypatch)
    held = await _agent_upsert(repo, uri, STALE + "Retry a declined card once.\n")
    assert held.outcome == "draft", held.note
    await repo.commit(
        {"src/billing.py": BILLING_PY.replace("return amount", "return amount * 100")}
    )
    await repo.follow()
    (mark,) = (await _get(repo, uri, repo.ns, repo.trunk)).stale_sections or []
    with as_writer(repo.ns, repo.trunk), over_http("knowledge.draft_decide"):
        out = await handle_knowledge_draft_decide(
            KnowledgeDraftDecideInput(
                org=ORG,
                namespace=repo.ns,
                source_uri=uri,
                draft_id=held.draft_id,
                decision="publish",
                approved_sha256=held.content_sha256,
            )
        )
    assert (out.outcome, out.revision, out.marks_cleared) == ("published", 2, [])
    await repo.follow()
    got = await _get(repo, uri, repo.ns, repo.trunk)
    assert got.revision == 2 and got.content.endswith("Retry a declined card once.\n")
    assert [m.mark_id for m in got.stale_sections or []] == [mark.mark_id]
