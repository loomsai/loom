"""code.draft_doc in process against ClickHouse, on repositories indexed commit by commit:
a module's draft whose every citation the index resolves and links to the indexed
commit; a rerun on unchanged inputs that writes nothing and asks no model; the purpose
from a docstring, a README or nothing; a tree that drafts ten modules a call and stops at
the author's drafts cap; two repositories drafted into one namespace; a rejection, a
redraft anyway, a person's edit and its replacement; the trunk's decisions as a public
document may show them, with the undecided ones counted and the set-aside ones left out
of both; and a published draft marked when its code changes, and again when a decision
it lists is superseded. Skips without LOOM_CH_HOST (house rule)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from tests.integration._indexed_repo import Repo, index_commit
from tests.integration._resources import unique_org
from tests.integration.test_draft_doc_facts import API, FILES

pytestmark = pytest.mark.asyncio

ORG = unique_org("draftdoc")
MAINTAINER, ALICE, BOB = "lead@example.com", "alice@example.com", "bob@example.com"
TEMPLATE = "https://github.com/{name}/blob/{{commit}}/{{path}}"
# A citation as the document links it: [path:start-end](url), the path's underscores
# escaped
LINKED = re.compile(r"\[(?P<path>[\w./\\-]+):(?P<start>\d+)(?:-(?P<end>\d+))?\]\((?P<url>[^)]+)\)")


@dataclass
class _Repo:
    git: Repo
    trunk: str  # its trunk code namespace
    name: str  # owner/name
    head: str = ""

    async def commit(self, files: dict[str, str | None]) -> str:
        self.head = self.git.commit(files)
        await index_commit(ORG, self.trunk, self.git, self.head, list(files))
        return self.head


@dataclass
class _Space:
    tmp: Path
    cfgs: list[Any] = field(default_factory=list)

    async def repo(self, files: dict[str, str]) -> _Repo:
        """acme/shop-<tag> registered beside the space's other repositories, with `files`
        indexed at one commit."""
        from server.code.domain.index.repos import RepoConfig, set_registry_repos

        tag = uuid.uuid4().hex[:6]
        git = Repo(self.tmp / f"shop-{tag}")
        cfg = RepoConfig(
            org=ORG,
            namespace=f"code-shop-{tag}",
            repo=f"acme/shop-{tag}",
            git_dir=str(git.root / ".git"),
            git_remote=f"https://github.com/acme/shop-{tag}.git",
            git_branch="main",
            path_prefixes=("",),
            github_token="",
            source="registry",
        )
        self.cfgs.append(cfg)
        set_registry_repos(self.cfgs, frozenset())
        r = _Repo(git, cfg.namespace, cfg.repo)
        await r.commit(dict(files))
        return r


@pytest.fixture
async def space(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Space]:
    """A server that requires sign-in, whose fleet runs this build, with no purpose model
    and the registry this test sets."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("set LOOM_CH_HOST to a ClickHouse")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    from server.auth import machines
    from server.code.app import draft_doc
    from server.code.app.index import repo_registry
    from server.code.domain.index.repos import set_registry_repos
    from server.core.ch import get_client
    from server.knowledge.app import decision_gate, decision_link_pass, document_rules
    from server.settings import settings

    await get_client().connect()
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _s: True)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(document_rules, "fleet_at", fleet_at)
    monkeypatch.setattr(decision_gate, "links_open", lambda: fleet_at(None, 0))
    # the decision-link pass reads the orgs holding rests_on edges again, this test's too
    monkeypatch.setattr(decision_link_pass, "_ORGS", None)
    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    monkeypatch.setattr(draft_doc, "_model", lambda: None)
    s = _Space(tmp_path)
    try:
        yield s
    finally:
        set_registry_repos([], frozenset())


@contextmanager
def acting(subject: str, *namespaces: str, role: str = "admin") -> Iterator[None]:
    """In-process calls in this block act as person `subject`'s token on `namespaces`
    with `role` (`admin` is a maintainer of a trunk), over HTTP."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.observability import invocation
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=subject,
            org=ORG,
            namespaces=namespaces,
            roles=(Role[role.upper()],),
            is_service_account=False,
        )
    )
    try:
        with invocation.http_call({}, "code.draft_doc"):
            yield
    finally:
        set_current_auth(before)


async def _draft(r: _Repo, path: str, **fields: Any) -> Any:
    from server.code.api.models_draft_doc import CodeDraftDocInput
    from server.code.app.draft_doc import handle_code_draft_doc

    return await handle_code_draft_doc(CodeDraftDocInput(org=ORG, repo=r.name, path=path, **fields))


async def _one(r: _Repo, path: str, **fields: Any) -> Any:
    (row,) = (await _draft(r, path, **fields)).documents
    return row


async def _text(namespace: str, row: Any) -> Any:
    """The draft `row` names, with its text and change note."""
    from server.knowledge.api.models_knowledge import KnowledgeGetInput
    from server.knowledge.app.document_reads import handle_knowledge_get

    got = await handle_knowledge_get(
        KnowledgeGetInput(
            org=ORG, namespace=namespace, source_uri=row.source_uri, draft_id=row.draft_id
        )
    )
    assert got.draft is not None, row
    return got.draft


async def _decide(
    namespace: str, row: Any, decision: Literal["publish", "reject"], note: str = ""
) -> Any:
    from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
    from server.knowledge.app.drafts import handle_knowledge_draft_decide

    draft = await _text(namespace, row)
    return await handle_knowledge_draft_decide(
        KnowledgeDraftDecideInput(
            org=ORG,
            namespace=namespace,
            source_uri=row.source_uri,
            draft_id=row.draft_id,
            decision=decision,
            approved_sha256=draft.content_sha256 if decision == "publish" else "",
            note=note,
        )
    )


async def _record(
    trunk: str,
    scenario: str,
    *,
    outcome: str = "",
    user_id: str = "-",
    subject: str = ALICE,
    stage: Literal["decided", "proposed"] = "decided",
    files: tuple[str, ...] = ("services/upload/api.py",),
    **fields: Any,
) -> str:
    """`decision.record` in the trunk naming `files`, with any other input `fields`: the
    decision's key."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record

    with acting(subject, trunk, role="writer"):
        out = await handle_decision_record(
            DecisionRecordInput(
                org=ORG,
                namespace=trunk,
                agent="claude",
                user_id=user_id,
                category="uploads",
                scenario=scenario,
                reasoning=f"Because {scenario.lower()} matters",
                outcome=outcome or f"Settled: {scenario.lower()}",
                stage=stage,
                files=list(files),
                **fields,
            )
        )
    return str(out.memory_key)


async def _set_aside(trunk: str, key: str, *, restore: bool = False) -> None:
    """`memory.set_aside` of the trunk's team decision at `key` for priority, or with
    `restore` its restore."""
    from server.memory.api.models_kinds import MemorySetAsideInput
    from server.memory.app.kind_records import handle_memory_set_aside

    with acting(ALICE, trunk, role="writer"):
        out = await handle_memory_set_aside(
            MemorySetAsideInput(
                org=ORG,
                namespace=trunk,
                agent="claude",
                memory_key=key,
                reason=None if restore else "priority",
                restore=restore,
            )
        )
    assert [row.changed for row in out.rows] == [True], out


async def _live(namespace: str, source_uri: str) -> Any:
    """`knowledge.get` of the live document at `source_uri`."""
    from server.knowledge.api.models_knowledge import KnowledgeGetInput
    from server.knowledge.app.document_reads import handle_knowledge_get

    return await handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=namespace, source_uri=source_uri)
    )


async def _marks(namespace: str, source_uri: str) -> list[Any]:
    """The open marks of the document at `source_uri`."""
    from server.knowledge.store import document_marks

    doc = (namespace, source_uri)
    return (await document_marks.open_of_documents(ORG, [doc])).get(doc, [])


def _frontmatter_decisions(content: str) -> list[str]:
    """The entries of the text's frontmatter `decisions` list."""
    front = content.split("\n---\n", 1)[0].splitlines()
    if "decisions:" not in front:
        return []
    out = []
    for ln in front[front.index("decisions:") + 1 :]:
        if not ln.startswith("  - "):
            break
        out.append(ln[4:].split("  #")[0].strip().strip('"'))
    return out


def _decision_lines(content: str) -> list[str]:
    """The listed lines of the text's Decisions section."""
    section = content.split("## Decisions\n\n", 1)[1]
    return [ln for ln in section.split("\n\n", 1)[0].splitlines() if ln.startswith("- ")]


async def test_a_module_draft_cites_resolved_lines(space: _Space) -> None:
    """AC 1: a maintainer drafts services/upload; every citation of its text resolves
    through code.verify_citations, and with a GitHub link template each links to its
    lines at the indexed commit."""
    from server.code.api.models_repos import CodeRepoSetDocumentsInput
    from server.code.api.models_verify import CodeVerifyCitationsInput
    from server.code.app.citations import handle_code_verify_citations
    from server.code.app.repo_admin import handle_code_repo_set_documents

    r = await space.repo(FILES)
    with acting(MAINTAINER, r.trunk):
        await handle_code_repo_set_documents(
            CodeRepoSetDocumentsInput(
                org=ORG,
                namespace=r.trunk,
                enabled=True,
                link_template=TEMPLATE.format(name=r.name),
            )
        )
        row = await _one(r, "services/upload")
        draft = await _text(r.trunk, row)
        verified = await handle_code_verify_citations(
            CodeVerifyCitationsInput(org=ORG, namespace=r.trunk, text=draft.content or "")
        )
    assert (row.outcome, row.source_uri, row.citations_dropped) == (
        "draft",
        "code-doc:services/upload",
        0,
    )
    assert row.facts == row.citations_checked > 0
    content = draft.content or ""
    linked = list(LINKED.finditer(content))
    assert len(linked) == row.facts
    for m in linked:
        lines = f"#L{m['start']}" + (f"-L{m['end']}" if m["end"] else "")
        path = m["path"].replace("\\", "")
        assert m["url"] == f"https://github.com/{r.name}/blob/{r.head}/{path}{lines}"
    located = [c for c in verified.citations if c["kind"] == "location"]
    assert located and {(c["verdict"], c["reason"]) for c in located} == {("resolved", "")}
    assert {c["path"] for c in located} >= {"services/upload/api.py", "services/billing/x.py"}


class _CountingModel:
    """A configured model that answers one sentence citing the first fact it was sent."""

    provider, model = "test", "test-purpose-1"

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, system: str, user: str, max_tokens: int = 1024, **_: Any) -> Any:
        self.calls += 1
        facts = json.loads(user.split("Facts (JSON):\n", 1)[1])
        return SimpleNamespace(text=f"It keeps what it is given ({facts[0]['citation']}).")


async def test_a_rerun_without_change_is_unchanged_and_calls_no_model(
    space: _Space, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 2: the second run on the same inputs, and a third after a commit outside the
    scope, are unchanged: no model call and no new draft."""
    from server.code.app import draft_doc

    r = await space.repo(FILES)
    model = _CountingModel()
    monkeypatch.setattr(draft_doc, "_model", lambda: model)
    with acting(MAINTAINER, r.trunk):
        first = await _one(r, "services/store")
        second = await _one(r, "services/store")
        await r.commit({"services/docs/guide.md": "# Guide\n\nHow to upload twice.\n"})
        third = await _one(r, "services/store")
        draft = await _text(r.trunk, first)
    assert (first.outcome, first.purpose_from, model.calls) == ("draft", "model", 1)
    assert "## Purpose (written by a model from the facts below)" in (draft.content or "")
    for again in (second, third):
        assert (again.outcome, again.draft_id) == ("unchanged", first.draft_id)
        assert again.review_url == first.review_url and again.facts == 0
    assert model.calls == 1


async def test_purpose_without_a_model(space: _Space) -> None:
    """AC 4: the purpose of a module with a docstring, of one with a README only, and of
    one with neither."""
    r = await space.repo(FILES)
    with acting(MAINTAINER, r.trunk):
        rows = [await _one(r, p) for p in ("services/upload", "services/billing", "services/store")]
        texts = [(await _text(r.trunk, row)).content or "" for row in rows]
    assert [row.purpose_from for row in rows] == ["docstring", "readme", "none"]
    assert "## Purpose\n\nUpload service. (services/upload/\\_\\_init\\_\\_.py:1-4)\n" in texts[0]
    assert "## Purpose\n\nCharges for uploads. Monthly. (" in texts[1]
    assert "## Purpose\n\nPurpose: not stated in the code.\n" in texts[2]


async def test_a_tree_drafts_ten_and_stops_at_the_author_cap(space: _Space) -> None:
    """AC 7: thirty modules and no open drafts: ten drafts a call, the cursor going on
    from the last, and the third call stops at the author's twenty open drafts with no
    row past the stop."""
    from server.knowledge.domain.drafts import AUTHOR_DRAFTS_MAX

    modules = {f"services/m{i:02d}/a.py": f"def run_{i}():\n    return {i}\n" for i in range(30)}
    r = await space.repo(modules)
    with acting(MAINTAINER, r.trunk):
        one = await _draft(r, "services", tree=True)
        two = await _draft(r, "services", tree=True, cursor=one.next_cursor)
        three = await _draft(r, "services", tree=True, cursor=two.next_cursor)
    assert [d.path for d in one.documents] == [f"services/m{i:02d}" for i in range(10)]
    assert {d.outcome for d in one.documents} == {"draft"}
    assert (one.remaining, one.stopped, one.next_cursor is not None) == (20, "", True)
    assert [d.path for d in two.documents] == [f"services/m{i:02d}" for i in range(10, 20)]
    assert (two.remaining, two.stopped) == (10, "")
    assert len(one.documents) + len(two.documents) == AUTHOR_DRAFTS_MAX
    assert (three.documents, three.stopped, three.remaining) == ([], "author_drafts_max", 10)
    assert three.next_cursor == two.next_cursor


async def test_two_repositories_into_one_namespace(space: _Space) -> None:
    """AC 8: two repositories' src drafted into one namespace of documents: each address
    names its repository, and the frontmatter names each decision with its trunk; once
    published by a writer who reads that trunk, the document rests on that decision."""
    src = {"src/app.py": "def start():\n    return 1\n"}
    a, b = await space.repo(src), await space.repo(src)
    key = await _record(a.trunk, "How the app starts", files=("src/app.py",))
    team = f"team-arch-{uuid.uuid4().hex[:6]}"
    with acting(MAINTAINER, a.trunk, b.trunk, team, role="writer"):
        first = await _draft(a, "src", namespace=team)
        second = await _draft(b, "src", namespace=team)
        text = (await _text(team, first.documents[0])).content or ""
    (ra,), (rb,) = first.documents, second.documents
    assert (first.namespace, second.namespace) == (team, team)
    assert ra.source_uri == f"code-doc:github.com/{a.name}/src"
    assert rb.source_uri == f"code-doc:github.com/{b.name}/src"
    assert _frontmatter_decisions(text) == [f"{a.trunk}/{key}"]
    assert "Held as a draft; nobody's search returns it until a writer of" in ra.note
    with acting(MAINTAINER, team, a.trunk, role="writer"):
        await _decide(team, ra, "publish")
        got = await _live(team, ra.source_uri)
    assert [(e.namespace, e.key, e.state) for e in got.rests_on or []] == [
        (a.trunk, key, "current")
    ]


async def test_rejected_then_again_then_edited(space: _Space) -> None:
    """AC 9: a draft rejected at the same inputs is skipped with who, when and why;
    `again` drafts it; once published and edited by a person, a redraft after a code
    change answers `edited_since_draft` and writes nothing, and `replace_edits` writes a
    draft whose change note says it replaces the edits."""
    from server.code.domain import draft_doc as dd
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    r = await space.repo(FILES)
    with acting(MAINTAINER, r.trunk):
        first = await _one(r, "services/store")
        await _decide(r.trunk, first, "reject", note="The purpose is wrong")
        skipped = await _one(r, "services/store")
        again = await _one(r, "services/store", again=True)
        published = await _decide(r.trunk, again, "publish")
        draft = await _text(r.trunk, again)
        edit = await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=ORG,
                namespace=r.trunk,
                source_uri=again.source_uri,
                title=draft.title,
                content=(draft.content or "") + "\nWe keep two copies.\n",
                expected_revision=published.revision,
            )
        )
        await r.commit({"services/store/s3.py": "def put(data):\n    return [data]\n"})
        edited = await _one(r, "services/store")
        replaced = await _one(r, "services/store", replace_edits=True)
        last = await _text(r.trunk, replaced)
    assert first.outcome == "draft"
    assert (skipped.outcome, skipped.skip_reason, skipped.draft_id) == ("skipped", "rejected", "")
    assert skipped.rejected is not None
    assert (skipped.rejected.by, skipped.rejected.note) == (
        f"{MAINTAINER} (person)",
        "The purpose is wrong",
    )
    assert skipped.rejected.at.endswith("Z")
    assert skipped.command.endswith("--again")
    assert (again.outcome, published.revision, edit.revision) == ("draft", 1, 2)
    assert (edited.outcome, edited.draft_id) == ("edited_since_draft", "")
    assert edited.command.endswith("--replace-edits")
    assert replaced.outcome == "draft" and replaced.draft_id not in ("", again.draft_id)
    assert last.base_revision == 2
    assert last.change_note.endswith(dd.REPLACES_EDITS.strip())


async def test_private_and_sensitive_decisions_are_left_out(space: _Space) -> None:
    """AC 10, AC 13's first part: of the trunk's decisions on a covered file, the
    document lists only the team one, in its record's words, and counts the undecided
    one; once a person records that key for themselves, it lists none."""
    r = await space.repo(FILES)
    team = await _record(r.trunk, "How uploads retry", outcome="Retry twice, then fail")
    await _record(r.trunk, "Where my upload notes go", user_id="alice")
    await _record(r.trunk, "Upload rack access", outcome="The badge PIN is 4471 for the rack")
    await _record(r.trunk, "Who answers upload pages", outcome="Page ops@example.com first")
    await _record(r.trunk, "Whether uploads resume", stage="proposed")
    with acting(MAINTAINER, r.trunk):
        before = await _text(r.trunk, await _one(r, "services/upload"))
    await _record(r.trunk, "How uploads retry", outcome="Retry once", user_id="bob", subject=BOB)
    with acting(MAINTAINER, r.trunk):
        after_row = await _one(r, "services/upload")
        after = await _text(r.trunk, after_row)
    text = before.content or ""
    assert _frontmatter_decisions(text) == [team]
    assert _decision_lines(text) == [
        f"- `{team}`: How uploads retry. Decided: Retry twice, then fail"
    ]
    assert "1 undecided decision touches these files" in text
    for word in ("upload notes", "4471", "ops@example.com", "Whether uploads resume"):
        assert word not in text, word
    assert after_row.outcome == "draft"
    assert _frontmatter_decisions(after.content or "") == []
    assert _decision_lines(after.content or "") == []
    assert "Retry once" not in (after.content or "")


async def test_undecided_then_decided_is_listed_on_redraft(space: _Space) -> None:
    """AC 13: decisions undecided at the first draft are counted, not listed; once one is
    decided, the redraft lists it as decided. Deleting the other, which the published
    document only counted, opens no mark on it."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    r = await space.repo(FILES)
    key = await _record(r.trunk, "How uploads are named", stage="proposed")
    other = await _record(r.trunk, "Whether uploads expire", stage="proposed")
    with acting(MAINTAINER, r.trunk):
        first = (await _text(r.trunk, await _one(r, "services/upload"))).content or ""
    assert await _record(r.trunk, "How uploads are named", outcome="By content hash") == key
    with acting(MAINTAINER, r.trunk):
        row = await _one(r, "services/upload")
        second = (await _text(r.trunk, row)).content or ""
    assert key not in first and other not in first
    assert "2 undecided decisions touch these files" in first
    assert row.outcome == "draft"
    assert _frontmatter_decisions(second) == [key]
    assert _decision_lines(second) == [
        f"- `{key}`: How uploads are named. Decided: By content hash"
    ]
    assert other not in second and "1 undecided decision touches these files" in second
    from server.knowledge.app import decision_link_pass

    with acting(MAINTAINER, r.trunk):
        await _decide(r.trunk, row, "publish")
        await handle_memory_delete(
            MemoryDeleteInput(org=ORG, namespace=r.trunk, agent="claude", memory_key=other)
        )
    await decision_link_pass.run()
    assert await _marks(r.trunk, row.source_uri) == []


async def test_a_set_aside_decision_is_listed_again_once_restored(space: _Space) -> None:
    """A decided decision on a covered file is listed; once it is set aside the redraft
    lists none, and once it is restored the next redraft lists it again."""
    r = await space.repo(FILES)
    key = await _record(r.trunk, "How uploads retry", outcome="Retry twice, then fail")
    line = f"- `{key}`: How uploads retry. Decided: Retry twice, then fail"

    async def redraft() -> tuple[str, str]:
        with acting(MAINTAINER, r.trunk):
            row = await _one(r, "services/upload")
            return row.outcome, (await _text(r.trunk, row)).content or ""

    _, listed = await redraft()
    await _set_aside(r.trunk, key)
    aside_outcome, aside = await redraft()
    await _set_aside(r.trunk, key, restore=True)
    restored_outcome, restored = await redraft()
    assert _frontmatter_decisions(listed) == [key] and _decision_lines(listed) == [line]
    assert aside_outcome == "draft" and _frontmatter_decisions(aside) == []
    assert key not in aside and "Retry twice" not in aside
    assert restored_outcome == "draft"
    assert _frontmatter_decisions(restored) == [key] and _decision_lines(restored) == [line]


async def test_a_set_aside_proposed_decision_is_not_counted_undecided(space: _Space) -> None:
    """Of two proposed decisions on a covered file, one set aside, the draft counts only
    the other as undecided. The count alone redrafts nothing, so this is the first draft."""
    r = await space.repo(FILES)
    idea = await _record(r.trunk, "Whether uploads resume", stage="proposed")
    await _record(r.trunk, "Whether uploads expire", stage="proposed")
    await _set_aside(r.trunk, idea)
    with acting(MAINTAINER, r.trunk):
        text = (await _text(r.trunk, await _one(r, "services/upload"))).content or ""
    assert "1 undecided decision touches these files" in text


async def test_many_undecided_rows_do_not_hide_decided_ones(space: _Space) -> None:
    """250 undecided decisions written after 3 decided ones, past the 200 decided rows a
    document reads: the 3 are listed, the 250 counted, and nothing reads as cut."""
    from server.code.app.draft_doc import DECISIONS_READ_MAX

    r = await space.repo(FILES)
    decided = [await _record(r.trunk, f"Upload rule {i}") for i in range(3)]
    gate = asyncio.Semaphore(8)

    async def undecided(i: int) -> None:
        async with gate:
            await _record(r.trunk, f"Upload idea {i}", stage="proposed")

    await asyncio.gather(*(undecided(i) for i in range(250)))
    assert 250 > DECISIONS_READ_MAX
    with acting(MAINTAINER, r.trunk):
        answer = await _draft(r, "services/upload")
        text = (await _text(r.trunk, answer.documents[0])).content or ""
    assert sorted(_frontmatter_decisions(text)) == sorted(decided)
    assert "250 undecided decisions touch these files" in text
    assert "decisions_truncated" not in answer.degraded


async def test_after_publication_marks_follow_code_and_decisions(space: _Space) -> None:
    """AC 3: the published draft is marked once a public symbol it lists changes and the
    follow pass runs, and again once a decision it lists is superseded."""
    from server.knowledge.app.anchor_pass import follow_repository

    r = await space.repo(FILES)
    key = await _record(r.trunk, "How uploads retry", outcome="Retry twice, then fail")
    with acting(MAINTAINER, r.trunk):
        row = await _one(r, "services/upload")
        text = (await _text(r.trunk, row)).content or ""
        await _decide(r.trunk, row, "publish")
        assert await _marks(r.trunk, row.source_uri) == []
        changed = API.replace(
            "def handle():\n    return _helper()", "def handle(retries=2):\n    return retries"
        )
        await r.commit({"services/upload/api.py": changed})
        result = await follow_repository(ORG, r.trunk)
        assert result is not None and not result.errors, result
        marked = await _marks(r.trunk, row.source_uri)
    assert _frontmatter_decisions(text) == [key]
    assert marked and {m.cause for m in marked} == {"code"}
    from server.knowledge.app import decision_link_pass

    await _record(r.trunk, "How uploads retry with backoff", supersedes=[key])
    await decision_link_pass.run()
    assert "decision" in {m.cause for m in await _marks(r.trunk, row.source_uri)}
