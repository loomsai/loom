"""The document check, in process on a repository indexed here and followed by the anchor
pass: knowledge.inspect names each broken anchor, unusable anchor declaration, broken
document link and gone source by document and section; a confirm mutes the anchor, a
repository scope clears the declaration, writing the missing document clears the link and
a rebuild clears the source, so a re-run after the fixes finds none; a moved page's
knowledge: link still points where it did; `finding` with `sample_cursor` pages every
place; a repository whose marks were mostly confirmed is low in that kind, naming its
switch; a section repeated in another document is found until `check: false` keeps one
out, through later writes, and one a word apart is found by its embeddings; and a
document and a section over their budgets are found, unless `loom-check: false` keeps the
document out."""

from __future__ import annotations

import sys
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration.test_document_marks_clearing import (  # noqa: E402
    NOTE,
    _confirm,
    _marked,
    over_http,
)
from tests.integration.test_living_documents_reads import (  # noqa: E402
    BILLING_PY,
    ORG,
    STALE,
    _Repo,
    as_writer,
)
from tests.integration.test_living_documents_reads import repo as repo  # noqa: E402

pytestmark = pytest.mark.asyncio


async def _inspect(env: _Repo, *namespaces: str, namespace: str = "", **fields: Any) -> Any:
    from server.knowledge.api.models_inspect import KnowledgeInspectInput
    from server.knowledge.app.inspect import handle_knowledge_inspect

    with as_writer(*(namespaces or (env.ns, env.trunk))):
        return await handle_knowledge_inspect(
            KnowledgeInspectInput(org=ORG, namespace=namespace or env.ns, **fields)
        )


def _finding(out: Any, code: str) -> Any:
    (found,) = [f for f in out.findings if f.code == code]
    return found


def _places(out: Any, code: str) -> list[tuple[str, str, int, str]]:
    return [(s.source_uri, s.section, s.line, s.detail) for s in _finding(out, code).sections]


async def test_a_broken_anchor_names_its_section_and_a_confirm_mutes_it(repo: _Repo) -> None:
    """AC: `charge` deleted on trunk leaves the section's anchor missing; the finding names
    the document, the section and the anchor as declared, never the commit; confirming
    the section mutes the anchor and the next report finds none."""
    uri, gone = await _marked(repo, code=BILLING_PY.split("\n\n\n", 1)[1])
    out = await _inspect(repo)
    found = _finding(out, "anchor_broken")
    assert (found.severity, found.count, found.samples) == ("warning", 1, [uri])
    ((doc, section, line, detail),) = _places(out, "anchor_broken")
    assert (doc, section, line) == (uri, "Billing", 0)
    assert detail.endswith("missing — nothing at the indexed head") and "charge" in detail
    assert gone[:7] not in found.model_dump_json()
    with as_writer(repo.ns, repo.trunk), over_http():
        await _confirm(repo, uri, ("Billing", gone), note=NOTE)
    assert _finding(await _inspect(repo), "anchor_broken").count == 0


async def test_an_unusable_anchor_declaration_names_its_warning(repo: _Repo) -> None:
    """A document that declares an anchor with no repository to resolve it in is
    reported with the write's warning; anchor_broken does not report it too. Written
    again with a repository tag, it is reported no more."""
    uri = f"doc://unscoped-{repo.rid}.md"
    await repo.write(uri, STALE, tags=[])
    out = await _inspect(repo)
    ((doc, _section, _line, detail),) = _places(out, "anchor_invalid")
    assert doc == uri and detail
    assert _finding(out, "anchor_broken").count == 0
    await repo.write(uri, STALE)
    cleared = _finding(await _inspect(repo), "anchor_invalid")
    assert (cleared.count, cleared.sections) == (0, [])


async def test_a_broken_link_is_found_until_its_document_exists(repo: _Repo) -> None:
    """A relative link and a knowledge: link into a namespace the caller cannot read are
    both broken, alike; writing the missing page clears the first, and a caller who
    reads the other namespace, where the target is, finds none."""
    other = f"{repo.ns}-other"
    text = f"# Intro\n\nSee [setup](setup.md) and [rates](knowledge:{other}/rates.md).\n"
    await repo.write("guide/intro.md", text)
    out = await _inspect(repo)
    # in key order: a document's links in text order
    assert _places(out, "document_link_broken") == [
        ("guide/intro.md", "Intro", 3, "link to `setup.md`: no Loom document there"),
        (
            "guide/intro.md",
            "Intro",
            3,
            f"link to `knowledge:{other}/rates.md`: no Loom document there",
        ),
    ]
    assert _finding(out, "document_link_broken").count == 1
    await repo.write("guide/setup.md", "# Setup\n\nInstall it.\n")
    assert [p[3] for p in _places(await _inspect(repo), "document_link_broken")] == [
        f"link to `knowledge:{other}/rates.md`: no Loom document there"
    ]
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    with as_writer(other):
        await handle_knowledge_upsert(
            KnowledgeUpsertInput(org=ORG, namespace=other, source_uri="rates.md", content="# R\n")
        )
    unread = await _inspect(repo)
    assert _finding(unread, "document_link_broken").count == 1
    clean = await _inspect(repo, repo.ns, repo.trunk, other)
    assert _finding(clean, "document_link_broken").count == 0


async def test_a_moved_pages_knowledge_link_still_points_where_it_did(repo: _Repo) -> None:
    """A page that names its own namespace in a knowledge: link, moved to another one,
    keeps its parse record: the link still names the namespace it was written in, where
    the target is, and not the one the page moved to, which has no such document."""
    from server.knowledge.api.models_knowledge import KnowledgeMoveInput
    from server.knowledge.app.move import handle_knowledge_move

    dst = f"{repo.ns}-moved"
    await repo.write("rates.md", "# Rates\n\nFixed.\n", tags=[])
    text = f"# Intro\n\nSee [rates](knowledge:{repo.ns}/rates.md).\n"
    await repo.write("guide/intro.md", text, tags=[])
    assert _finding(await _inspect(repo), "document_link_broken").count == 0
    with as_writer(repo.ns, dst):
        out = await handle_knowledge_move(
            KnowledgeMoveInput(
                org=ORG, namespace=repo.ns, to_namespace=dst, source_uris=["guide/intro.md"]
            )
        )
    assert [r.moved for r in out.results] == [True]
    moved = await _inspect(repo, dst, repo.ns, namespace=dst)
    assert _finding(moved, "document_link_broken").count == 0
    # a reader of the new namespace alone cannot read the target: the link reads broken
    unread = await _inspect(repo, dst, namespace=dst)
    assert [p[3] for p in _places(unread, "document_link_broken")] == [
        f"link to `knowledge:{repo.ns}/rates.md`: no Loom document there"
    ]


async def test_a_gone_source_is_found_until_the_page_is_rebuilt(repo: _Repo) -> None:
    """A page built from a deleted document names no source; a rebuild without it finds
    none."""
    from server.knowledge.api.models_knowledge import KnowledgeDeleteInput
    from server.knowledge.app.writes import handle_knowledge_delete

    await repo.write("kb/source.md", "# Source\n\nRates are fixed.\n")
    await repo.write(
        "kb/page.md",
        "# Page\n\nRates are fixed.\n",
        derived_from=[{"source_uri": "kb/source.md", "revision": 1}],
    )
    with as_writer(repo.ns, repo.trunk):
        await handle_knowledge_delete(
            KnowledgeDeleteInput(org=ORG, namespace=repo.ns, source_uri="kb/source.md")
        )
    out = await _inspect(repo)
    assert _places(out, "derived_from_gone") == [
        ("kb/page.md", "", 0, "a source it was built from was deleted")
    ]
    assert "kb/source.md" not in _finding(out, "derived_from_gone").model_dump_json()
    await repo.write("kb/page.md", "# Page\n\nRates are fixed.\n", derived_from=[])
    assert _finding(await _inspect(repo), "derived_from_gone").count == 0


async def test_finding_pages_every_place(repo: _Repo) -> None:
    """A report lists `sample_limit` places and a cursor; `finding` with each cursor
    lists the rest, each place once, until none remains."""
    lines = "".join(f"[page {i}](missing-{i}.md)\n\n" for i in range(5))
    await repo.write("guide/many.md", f"# Many\n\n{lines}")
    first = _finding(await _inspect(repo, sample_limit=2), "document_link_broken")
    assert len(first.sections) == 2 and first.next_sample_cursor and not first.samples_complete
    seen = [s.line for s in first.sections]
    cursor = first.next_sample_cursor
    while cursor:
        out = await _inspect(
            repo, finding="document_link_broken", sample_cursor=cursor, sample_limit=2
        )
        assert [f.code for f in out.findings] == ["document_link_broken"]
        page = _finding(out, "document_link_broken")
        seen += [s.line for s in page.sections]
        cursor = page.next_sample_cursor
    assert seen == [3, 5, 7, 9, 11] and page.samples_complete


async def test_a_repository_mostly_confirmed_is_low_in_that_kind(
    repo: _Repo, ch_client: Any
) -> None:
    """Twelve body changes of inline anchors closed in the window, ten by a confirm: the
    repository is low in that channel and that change kind, each naming its switch, and
    its totals carry the precision."""
    from server.core.datetimes import naive_utc_now

    await repo.write(f"doc://scoped-{repo.rid}.md", STALE)
    at = naive_utc_now() - timedelta(days=1)
    for k in range(12):
        how, closer = ("confirmed", "person") if k < 10 else ("text_changed", "agent")
        ch_client.command(
            "INSERT INTO loom.document_mark_events (org, repo_id, day, namespace, source_uri,"
            " mark_id, at, cause, event, opened_at, channel, state, change_kind, how, closer)"
            " VALUES ({org:String}, {rid:String}, toDate({at:DateTime64(3)}), {ns:String},"
            " 'doc://x.md', {mark:UUID}, {at:DateTime64(3)}, 'code', 'part_closed',"
            " {at:DateTime64(3)}, 'inline', 'changed', 'body', {how:String}, {closer:String})",
            parameters={
                "org": ORG,
                "rid": repo.rid,
                "at": at,
                "ns": repo.ns,
                "mark": str(uuid.uuid4()),
                "how": how,
                "closer": closer,
            },
        )
    out = await _inspect(repo)
    low = _finding(out, "anchor_precision_low")
    assert (low.count, low.population, low.window_seconds) == (1, 1, 30 * 86_400)
    assert [(r.repo, r.dimension, r.value, r.closed) for r in low.repositories] == [
        (repo.rid, "change_kind", "body", 12),
        (repo.rid, "channel", "inline", 12),
    ]
    assert all(r.precision == pytest.approx(2 / 12) for r in low.repositories)
    assert "body_marks" in low.repositories[0].remedy
    (totals,) = [t for t in out.repositories if t.repo == repo.rid]
    assert totals.precision is not None
    shares = totals.precision.confirms
    assert (shares.confirms, shares.by_person, shares.by_agent) == (10, 10, 0)


# a section long enough to compare (400 characters or more)
DEPLOY = (
    "The deployment pipeline builds every image, signs it, pushes it to the registry and "
    "rolls it out region by region with a health gate between each region. "
) * 4


async def _check_switch(env: _Repo, uri: str, *, check: bool) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
    from server.knowledge.app.writes import handle_knowledge_update_metadata

    with as_writer(env.ns, env.trunk):
        return await handle_knowledge_update_metadata(
            KnowledgeUpdateMetadataInput(org=ORG, namespace=env.ns, source_uri=uri, check=check)
        )


def _ours(out: Any, code: str) -> list[Any]:
    return [s for s in _finding(out, code).sections if s.source_uri.startswith("guide/")]


async def test_a_repeated_section_is_found_until_check_false_keeps_one_out(
    repo: _Repo,
) -> None:
    await repo.write("guide/deploy.md", f"# Deploy\n\n## Rollout\n\n{DEPLOY}\n")
    await repo.write(
        "guide/ops.md", f"# Ops\n\n## Rollout\n\n{DEPLOY}\n\n## Paging\n\nCall the on-call.\n"
    )
    found = _ours(await _inspect(repo), "near_duplicate_sections")
    assert [(s.source_uri, s.section) for s in found] == [
        ("guide/deploy.md", "Rollout"),
        ("guide/ops.md", "Rollout"),
    ]
    assert found[0].group == found[1].group and not found[0].boilerplate
    assert "`guide/ops.md` › Rollout" in found[0].detail
    one = _finding(await _inspect(repo, source_uri="guide/ops.md"), "near_duplicate_sections")
    assert [s.source_uri for s in one.sections] == ["guide/ops.md"] and one.count == 1
    assert (await _check_switch(repo, "guide/ops.md", check=False)).check is False
    # a later text write keeps the switch
    await repo.write(
        "guide/ops.md", f"# Ops\n\n## Rollout\n\n{DEPLOY}\n\n## Paging\n\nCall twice.\n"
    )
    assert _ours(await _inspect(repo), "near_duplicate_sections") == []
    assert (await _check_switch(repo, "guide/ops.md", check=True)).check is True
    assert len(_ours(await _inspect(repo), "near_duplicate_sections")) == 2


async def test_near_identical_text_is_found_by_its_embeddings(repo: _Repo) -> None:
    """Sections one word apart hold different text, so only their stored embeddings pair
    them, at or above the uncalibrated threshold: each names the other with the cosine."""
    await repo.write("guide/deploy.md", f"# Deploy\n\n## Rollout\n\n{DEPLOY}\n")
    edited = DEPLOY.replace("signs", "stamps", 1)
    await repo.write("guide/ops.md", f"# Ops\n\n## Rollout\n\n{edited}\n")
    found = _ours(await _inspect(repo), "near_duplicate_sections")
    assert [(s.source_uri, s.section) for s in found] == [
        ("guide/deploy.md", "Rollout"),
        ("guide/ops.md", "Rollout"),
    ]
    assert found[0].detail.startswith("near-identical to `guide/ops.md` › Rollout (cosine ")
    assert found[1].detail.startswith("near-identical to `guide/deploy.md` › Rollout (cosine ")
    # one word in 600 characters: the cosine rounds to 1.00 at two decimals
    assert float(found[0].detail.rsplit(" ", 1)[1].rstrip(")")) >= 0.95


async def test_a_document_and_a_section_over_budget_are_found(repo: _Repo) -> None:
    words = "word " * 300  # 1,500 bytes
    await repo.write("guide/big.md", f"# Big\n\n## Part\n\n{words}\n\n## Small\n\nx\n")
    await repo.write("guide/off.md", f"---\nloom-check: false\n---\n# Off\n\n## Part\n\n{words}\n")
    out = await _inspect(repo, document_budget_bytes=1_024, section_budget_bytes=1_024)
    (doc,) = _ours(out, "document_over_budget")
    assert (doc.source_uri, doc.section) == ("guide/big.md", "")
    assert doc.detail.endswith("bytes; the budget is 1024")
    (sec,) = _ours(out, "section_over_budget")
    assert (sec.source_uri, sec.section) == ("guide/big.md", "Part")
    # the default budgets find neither
    default = await _inspect(repo)
    assert _ours(default, "document_over_budget") == _ours(default, "section_over_budget") == []
