"""The stale list, in process on a repository indexed here and followed by the anchor
pass: `knowledge.list stale` holds the stale document with its marks and its
repository's check state, also when the pass finds no git mirror, keeps failing or
trails the indexed code; `repo` lists the namespaces the caller reads and no other; a
caller who cannot read the repository, sending `repo` or scoping documents to it, is
told nothing a repository this server does not know would not tell them, on the list
and on knowledge.inspect."""

from __future__ import annotations

import sys
import time
import uuid
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration.test_living_documents_reads import (  # noqa: E402
    BILLING_PY,
    ORG,
    STALE,
    _Repo,
    _stale_and_fresh,
    as_writer,
)
from tests.integration.test_living_documents_reads import repo as repo  # noqa: E402

pytestmark = pytest.mark.asyncio


async def _list(env: _Repo, *namespaces: str, **fields: Any) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeListInput
    from server.knowledge.app.document_reads import handle_knowledge_list

    with as_writer(*namespaces):
        return await handle_knowledge_list(KnowledgeListInput(org=ORG, namespace=env.ns, **fields))


async def _inspect(env: _Repo, *namespaces: str) -> Any:
    from server.knowledge.api.models_inspect import KnowledgeInspectInput
    from server.knowledge.app.inspect import handle_knowledge_inspect

    with as_writer(*namespaces):
        return await handle_knowledge_inspect(KnowledgeInspectInput(org=ORG, namespace=env.ns))


async def _write_in(env: _Repo, namespace: str, uri: str) -> None:
    """A document of `namespace` citing `charge`, scoped to the repository."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    with as_writer(namespace, env.trunk):
        await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=ORG,
                namespace=namespace,
                source_uri=uri,
                content=STALE,
                tags=[f"repo:{env.rid}"],
            )
        )


async def test_the_stale_list_holds_the_stale_document_with_its_check_state(
    repo: _Repo,
) -> None:
    """AC 12 (`checked` on the list): the document whose cited function changed is the
    stale list's one row, with its mark, and `checked` says the repository is checked up
    to the commit, also with `exclude_replaced`, as no replaces edge names it; an ordinary
    list carries the fresh document's tracked repository."""
    stale, fresh, changed = await _stale_and_fresh(repo)
    out = await _list(repo, repo.ns, repo.trunk, stale=True, order="stale_since")
    assert [r.source_uri for r in out.rows] == [stale]
    kept = await _list(
        repo, repo.ns, repo.trunk, stale=True, order="stale_since", exclude_replaced=True
    )
    assert [r.source_uri for r in kept.rows] == [stale]
    (row,) = out.rows
    assert [m.state for m in row.marks] == ["changed"] and row.tracks_code_in == [repo.rid]
    assert row.text_owner is not None and row.text_owner.kind == "loom"
    (checked,) = out.checked
    assert (checked.repo, checked.state, checked.code_namespace) == (
        repo.rid,
        "checked",
        repo.trunk,
    )
    assert checked.checked_commit == changed
    every = {r.source_uri: r for r in (await _list(repo, repo.ns, repo.trunk)).rows}
    assert every[fresh].marks == [] and every[fresh].tracks_code_in == [repo.rid]


async def _listed_with_its_check(env: _Repo, stale: str) -> Any:
    """The stale list's one row, the stale document with its open mark, and the check of
    the repository the mark names."""
    out = await _list(env, env.ns, env.trunk, stale=True)
    (row,) = out.rows
    assert row.source_uri == stale and [(m.state, m.repos) for m in row.marks] == [
        ("changed", [env.rid])
    ]
    (checked,) = out.checked
    assert (checked.repo, checked.code_namespace) == (env.rid, env.trunk)
    return checked


async def _unchecked_commit(env: _Repo) -> str:
    """A commit the index takes and no anchor pass has checked yet."""
    return await env.commit({"src/billing.py": BILLING_PY + "\n\ndef void(card):\n    return 0\n"})


async def test_a_host_with_no_git_mirror_lists_not_checked(repo: _Repo) -> None:
    """AC 12 (list): a pass on a host that holds no git mirror of the repository leaves
    the stale list's check of it `not_checked` with `no_mirror`, never checked, while the
    marks it raised before stay listed."""
    stale, _, _ = await _stale_and_fresh(repo)
    await _unchecked_commit(repo)
    git = repo.repo.root / ".git"
    git.rename(git.with_name("elsewhere.git"))
    await repo.follow()
    checked = await _listed_with_its_check(repo, stale)
    assert (checked.state, checked.reason) == ("not_checked", "no_mirror")
    assert checked.reason_text == "no git mirror on this server"


async def test_a_repository_whose_passes_fail_lists_failing_with_the_error(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 12 (list): after two failed passes the stale list's check reads `failing` with
    the kind of the pass's error, to a reader of the repository only."""
    from server.knowledge.app import anchor_pass
    from server.knowledge.app.anchor_pass import AnchorPassResult, follow_all

    stale, _, changed = await _stale_and_fresh(repo)
    await _unchecked_commit(repo)

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("git diff: bad object")

    monkeypatch.setattr(anchor_pass, "_under_lease", broken)
    for _ in range(2):
        await follow_all(AnchorPassResult(), until=time.monotonic() + 60)
    checked = await _listed_with_its_check(repo, stale)
    assert (checked.state, checked.checked_commit) == ("failing", changed)
    assert checked.error == "RuntimeError"
    (unread,) = (await _list(repo, repo.ns, stale=True)).checked
    assert (unread.state, unread.error, unread.checked_commit) == ("failing", "", "")


async def test_a_repository_trailing_its_index_lists_behind(repo: _Repo) -> None:
    """AC 12 (list): a repository whose pass has seen its indexed head unchecked for more
    than 30 minutes reads `behind`, with the commit checked, the head and the lag."""
    from server.code.app import memory_links as code
    from server.core.datetimes import naive_utc_now
    from server.knowledge.domain.anchor_check import PASS_KEY, PassDetail
    from server.knowledge.domain.marks import iso

    stale, _, changed = await _stale_and_fresh(repo)
    head = await _unchecked_commit(repo)
    key = (ORG, repo.trunk)
    stored = await code.index_states([key], (PASS_KEY,))
    detail = PassDetail.from_json(stored[key][PASS_KEY]["detail"])
    trailing = replace(detail, head=head, behind_since=iso(naive_utc_now() - timedelta(hours=1)))
    await code.write_states(PASS_KEY, {key: (trailing.outcome, trailing.to_json())})
    checked = await _listed_with_its_check(repo, stale)
    assert (checked.state, checked.checked_commit, checked.indexed_head) == (
        "behind",
        changed,
        head,
    )
    assert checked.lag_s >= 3600


async def test_repo_lists_the_namespaces_the_caller_reads_and_no_other(repo: _Repo) -> None:
    """Fails when `repo` lists a stale document of a namespace the caller cannot read."""
    other_ns, other = f"{repo.ns}-other", f"doc://other-{repo.rid}.md"
    await _write_in(repo, other_ns, other)
    stale, _, _ = await _stale_and_fresh(repo)
    mine = await _list(repo, repo.ns, repo.trunk, stale=True, repo=repo.trunk)
    assert [(r.namespace, r.source_uri) for r in mine.rows] == [(repo.ns, stale)]
    both = await _list(repo, repo.ns, other_ns, repo.trunk, stale=True, repo=repo.trunk)
    assert sorted((r.namespace, r.source_uri) for r in both.rows) == sorted(
        [(repo.ns, stale), (other_ns, other)]
    )


async def test_a_repository_the_caller_cannot_read_answers_as_an_unknown_one(
    repo: _Repo,
) -> None:
    """D-135 and D-163: a reader of the documents who cannot read the repository gets the
    same `repo` answer as for a name this server does not know; on the stale list the
    repository a row's mark names is checked with its state alone; knowledge.inspect
    lists it to a reader of the repository only."""
    stale, _, changed = await _stale_and_fresh(repo)

    async def by_repo(ref: str) -> str:
        out = await _list(repo, repo.ns, stale=True, repo=ref)
        assert out.rows == [] and [c.reason for c in out.checked] == ["unknown"]
        return out.model_dump_json().replace(ref, "<ref>")

    assert await by_repo(repo.trunk) == await by_repo("code-nothing-here")
    out = await _list(repo, repo.ns, stale=True)
    assert [r.source_uri for r in out.rows] == [stale]
    (checked,) = out.checked
    assert (checked.repo, checked.state) == (repo.rid, "checked")
    served = out.model_dump_json()
    for secret in (changed[:7], repo.trunk, "src.billing::charge"):
        assert secret not in served, secret
    assert (await _inspect(repo, repo.ns)).repositories == []
    (listed,) = (await _inspect(repo, repo.ns, repo.trunk)).repositories
    assert (listed.repo, listed.open_marks, len(listed.trend)) == (repo.rid, 1, 30)
    assert listed.trend[-1].raised == 1


@pytest.mark.parametrize("form", ["name", "url", "tag"])
async def test_a_scope_the_writer_cannot_read_answers_as_an_unknown_one(
    repo: _Repo, form: str
) -> None:
    """D-163: documents a writer who cannot read the repository scopes to it, by its
    `loom-repo:` name, its URL form or a `repo:` tag, get the stale list's `checked` and
    knowledge.inspect's `repositories` and `anchors` that a scope naming a repository this
    server does not know gets, and none of them names the repository."""
    from server.knowledge.api.models_inspect import KnowledgeInspectInput
    from server.knowledge.api.models_knowledge import KnowledgeListInput, KnowledgeUpsertInput
    from server.knowledge.app.document_reads import handle_knowledge_list
    from server.knowledge.app.inspect import handle_knowledge_inspect
    from server.knowledge.app.writes import handle_knowledge_upsert

    tag = repo.trunk.removeprefix("code-widgets-")
    scopes = {
        "name": (f"acme/widgets-{tag}", f"acme/nothing-{tag}"),
        "url": (f"github.com/acme/widgets-{tag}", f"github.com/acme/nothing-{tag}"),
        "tag": (repo.rid, uuid.uuid4().hex[: len(repo.rid)]),
    }

    async def answers(ref: str, kind: str) -> str:
        namespace = f"{repo.ns}-{form}-{kind}"
        head, tags = (
            (f"---\nloom-repo: {ref}\n---\n", []) if form != "tag" else ("", [f"repo:{ref}"])
        )
        with as_writer(namespace):
            await handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=ORG,
                    namespace=namespace,
                    source_uri="doc://scoped.md",
                    content=head + STALE,
                    tags=tags,
                )
            )
            listed = await handle_knowledge_list(
                KnowledgeListInput(org=ORG, namespace=namespace, stale=True)
            )
            report = await handle_knowledge_inspect(
                KnowledgeInspectInput(org=ORG, namespace=namespace)
            )
        assert report.skipped == [], report.skipped
        return "\n".join(
            part.model_dump_json()
            for part in (*listed.checked, *report.repositories, report.anchors)
        )

    unreadable, unknown = scopes[form]
    secret = await answers(unreadable, "secret")
    assert secret == await answers(unknown, "none")
    assert '"anchored_documents":1' in secret  # the refused anchor is counted alike
    for name in (repo.rid, repo.trunk, f"widgets-{tag}"):
        assert name not in secret, name
