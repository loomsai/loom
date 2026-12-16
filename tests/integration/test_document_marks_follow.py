"""Document marks end to end against a live ClickHouse: a real git repository is indexed
commit by commit, a document anchored to its code is written in process, and the
`code_doc_anchors` follow pass marks the section when its code is renamed, its body or
signature changes or it is deleted, and flags it returned when the code comes back. A
section anchoring a class is marked by an edit of a method it cites, not of one it does
not. A commit that changes only comments, whitespace, layout, a docstring or a JSDoc
comment, or a section rewritten before the pass reached its commit, raises nothing; a
host without the repository's mirror skips it. A move carries an open mark and the
anchors' commits to the arrival, a delete closes the marks and a restore reopens them
with the anchors. A waited `code.refresh` answers once the mark of the commit it indexed
is written, and every column of the rows a pass writes reads back as built.

The repository's own guide, brought over by the documents leg, is marked by a push that
changes its code alone, and not by one that also fixes its section (FR-10): a squash
merge, a rebase merge in either order, or a push longer than one ingest pass.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.integration._anchored_repo import Anchored, anchored_repo, episodes
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("kfollow")
BILLING = "src/billing.py"
CHARGE = '''def charge(card, amount):
    """Charge the card."""
    total = amount + 1
    return total


def refund(card, amount):
    return amount
'''
TEXT = (
    "# Guide\n\n## Billing\n\n<!-- loom:covers src/billing.py#charge -->\n\n"
    "Call `charge` with the card.\n\n## Refunds\n\n<!-- loom:covers src/billing.py#refund -->"
    "\n\nCall `refund`.\n"
)


@pytest.fixture
async def indexed(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Anchored]:
    async with anchored_repo(ORG, tmp_path, monkeypatch, {BILLING: CHARGE}) as env:
        yield env


async def _written(env: Anchored) -> str:
    """The document written and followed once at the indexed head."""
    await env.write(TEXT)
    await env.follow()
    assert await env.marks() == {}
    return env.head


async def test_a_rename_opens_a_moved_mark_naming_the_commit(indexed: Anchored) -> None:
    await _written(indexed)
    renamed = await indexed.commit({BILLING: CHARGE.replace("def charge(", "def charge_card(")})
    await indexed.follow()
    marks = await indexed.marks()
    assert set(marks) == {"Billing"}
    mark = marks["Billing"]
    assert (mark.cause, mark.first_commit, mark.latest_commit) == ("code", renamed, renamed)
    (part,) = mark.parts
    assert (part["state"], part["latest_commit"], part["latest_author"]) == (
        "moved",
        renamed,
        "it",
    )
    assert part["place"] == {
        "path": BILLING,
        "name": "src.billing::charge_card",
        "start_line": 1,
        "end_line": 4,
    }


async def test_a_later_body_edit_reads_changed_kind_body_naming_that_commit(
    indexed: Anchored,
) -> None:
    await _written(indexed)
    renamed_text = CHARGE.replace("def charge(", "def charge_card(")
    renamed = await indexed.commit({BILLING: renamed_text})
    await indexed.follow()
    (opened,) = (await indexed.marks()).values()
    edited = await indexed.commit({BILLING: renamed_text.replace("amount + 1", "amount + 2")})
    await indexed.follow()
    (mark,) = (await indexed.marks()).values()
    assert mark.mark_id == opened.mark_id
    assert (mark.first_commit, mark.latest_commit) == (renamed, edited)
    (part,) = mark.parts
    assert (part["state"], part["change_kind"]) == ("changed", "body")
    assert (part["first_commit"], part["latest_commit"]) == (renamed, edited)


async def test_a_parameter_change_reads_kind_signature(indexed: Anchored) -> None:
    await _written(indexed)
    changed = await indexed.commit(
        {BILLING: CHARGE.replace("def charge(card, amount)", "def charge(card, amount, fee)")}
    )
    await indexed.follow()
    marks = await indexed.marks()
    assert set(marks) == {"Billing"}
    (part,) = marks["Billing"].parts
    assert (part["state"], part["change_kind"], part["latest_commit"]) == (
        "changed",
        "signature",
        changed,
    )


async def test_whitespace_comment_and_docstring_commits_raise_no_mark(indexed: Anchored) -> None:
    await _written(indexed)
    commented = CHARGE.replace(
        "    total = amount + 1\n", "    # one fee\n    total = amount  +  1\n"
    )
    await indexed.commit({BILLING: commented})
    await indexed.follow()
    await indexed.commit({BILLING: commented.replace("Charge the card.", "Charge it once.")})
    await indexed.follow()
    assert await indexed.marks() == {}


INVOICE = "src/invoice.py"
INVOICE_CODE = """class Invoice:
    def total(self, amount):
        return amount + 1

    def tax(self, amount):
        return amount
"""


async def test_a_class_anchor_marks_an_edit_of_a_method_its_section_cites_alone(
    indexed: Anchored,
) -> None:
    """The section anchors the class and cites its `total`: an edit of `tax` raises
    nothing, an edit of `total` a body change on the class anchor and on the automatic
    anchor `total`, written as code, draws."""
    await indexed.commit({INVOICE: INVOICE_CODE})
    await indexed.write(
        "# Guide\n\n## Invoices\n\n<!-- loom:covers src/invoice.py#Invoice -->\n\n"
        "Call `total` on an invoice.\n"
    )
    await indexed.follow()
    assert await indexed.marks() == {}
    taxed = INVOICE_CODE.replace("        return amount\n", "        return amount * 2\n")
    await indexed.commit({INVOICE: taxed})
    await indexed.follow()
    assert await indexed.marks() == {}
    edited = await indexed.commit({INVOICE: taxed.replace("amount + 1", "amount + 2")})
    await indexed.follow()
    marks = await indexed.marks()
    assert set(marks) == {"Invoices"}
    assert len(marks["Invoices"].parts) == 2
    parts = {p["channel"]: p for p in marks["Invoices"].parts}
    assert set(parts) == {"inline", "automatic"}
    for channel, name in (
        ("inline", "src.invoice::Invoice"),
        ("automatic", "src.invoice::Invoice::total"),
    ):
        part = parts[channel]
        assert (part["place"]["name"], part["state"], part["change_kind"]) == (
            name,
            "changed",
            "body",
        )
        assert part["latest_commit"] == edited


async def test_deleting_the_cited_function_opens_a_missing_part(indexed: Anchored) -> None:
    await _written(indexed)
    deleted = await indexed.commit({BILLING: "def refund(card, amount):\n    return amount\n"})
    await indexed.follow()
    marks = await indexed.marks()
    assert set(marks) == {"Billing"}
    (part,) = marks["Billing"].parts
    assert (part["state"], part["latest_commit"]) == ("missing", deleted)


PAY = "src/pay.ts"
PAY_CODE = """/** Pays the card once. */
export function pay(card: string, amount: number): number {
  return amount + 1;
}
"""


async def test_jsdoc_only_and_layout_only_commits_raise_no_mark(indexed: Anchored) -> None:
    """A JSDoc edit and a reflowed parameter list raise nothing; the body edit after them
    does, so the anchor is followed throughout."""
    await indexed.commit({PAY: PAY_CODE})
    await indexed.write(
        "# Guide\n\n## Paying\n\n<!-- loom:covers src/pay.ts#pay -->\n\nCall `pay`.\n"
    )
    await indexed.follow()
    await indexed.commit({PAY: PAY_CODE.replace("Pays the card once.", "Pays the card.")})
    await indexed.follow()
    reflowed = PAY_CODE.replace(
        "pay(card: string, amount: number): number {",
        "pay(\n  card: string,\n  amount: number\n): number {",
    )
    await indexed.commit({PAY: reflowed})
    await indexed.follow()
    assert await indexed.marks() == {}
    edited = await indexed.commit({PAY: reflowed.replace("amount + 1", "amount + 2")})
    await indexed.follow()
    (part,) = (await indexed.marks())["Paying"].parts
    assert (part["state"], part["change_kind"], part["latest_commit"]) == (
        "changed",
        "body",
        edited,
    )


async def test_returned_code_keeps_the_mark_open_and_flags_returned(indexed: Anchored) -> None:
    """The part keeps naming the commit the code came back from, the one a
    `--returned` confirm names."""
    await _written(indexed)
    changed = await indexed.commit({BILLING: CHARGE.replace("amount + 1", "amount + 2")})
    await indexed.follow()
    (opened,) = (await indexed.marks()).values()
    await indexed.commit({BILLING: CHARGE})
    await indexed.follow()
    (mark,) = (await indexed.marks()).values()
    assert (mark.mark_id, mark.open) == (opened.mark_id, True)
    (part,) = mark.parts
    assert (part["state"], part["latest_commit"]) == ("returned", changed)
    assert part["returned_at"]


async def test_a_section_rewritten_before_the_pass_reached_its_commit_gets_no_mark(
    indexed: Anchored,
) -> None:
    """The writer fixed the section after the code changed and before the pass: its
    anchor is anchored at the changed commit, and the pass leaves it."""
    await _written(indexed)
    await indexed.commit({BILLING: CHARGE.replace("amount + 1", "amount + 2")})
    await indexed.write(TEXT.replace("with the card.", "with the card; it adds two."))
    await indexed.follow()
    assert await indexed.marks() == {}


async def test_no_mirror_host_skips_and_records_it(indexed: Anchored) -> None:
    from server.code.app import memory_links as code
    from server.code.domain.index.repos import repo_for_namespace, set_registry_repos
    from server.knowledge.domain.anchor_check import PASS_KEY, PassDetail

    await _written(indexed)
    cfg = repo_for_namespace(ORG, indexed.trunk)
    assert cfg is not None
    set_registry_repos(
        [dataclasses.replace(cfg, git_dir=str(indexed.repo.root / "absent.git"))], frozenset()
    )
    await indexed.commit({BILLING: CHARGE.replace("amount + 1", "amount + 2")})
    result = await indexed.follow()
    assert result.skipped
    rows, _ = await code.state_rows_for_keys([PASS_KEY], pairs=[(ORG, indexed.trunk)])
    detail = PassDetail.from_json(rows[PASS_KEY][(ORG, indexed.trunk)].get("detail"))
    assert (detail.outcome, bool(detail.skipped_reason)) == ("skipped", True)
    assert await indexed.marks() == {}


async def test_a_commit_touching_300_definitions_leaves_one_mark_per_section(
    indexed: Anchored,
) -> None:
    many = "src/many.py"

    def source(step: int) -> str:
        return "\n\n".join(f"def f{i}(x):\n    return x + {i + step}\n" for i in range(300))

    await indexed.commit({many: source(0)})
    text = (
        "# Many\n\n## Three\n\n<!-- loom:covers src/many.py#f0 src/many.py#f1 src/many.py#f2 -->"
        "\n\nThe first three.\n\n## One\n\n<!-- loom:covers src/many.py#f150 -->\n\nThe middle."
        "\n\n## Untouched\n\n<!-- loom:covers src/billing.py#charge -->\n\nCharging.\n"
    )
    await indexed.write(text)
    await indexed.follow()
    changed = await indexed.commit({many: source(1)})
    await indexed.follow()
    marks = await indexed.marks()
    assert set(marks) == {"Three", "One"}
    three = sorted(p["declared"] for p in marks["Three"].parts)
    assert three == ["src/many.py#f0", "src/many.py#f1", "src/many.py#f2"]
    assert [p["declared"] for p in marks["One"].parts] == ["src/many.py#f150"]
    assert {p["latest_commit"] for m in marks.values() for p in m.parts} == {changed}


async def test_a_delete_closes_the_mark_and_a_restore_reopens_it_with_its_anchors(
    indexed: Anchored, ch_client: Any
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeDeleteInput, KnowledgeRestoreInput
    from server.knowledge.app.restore import handle_knowledge_restore
    from server.knowledge.app.writes import handle_knowledge_delete

    def live_anchors() -> set[str]:
        result = ch_client.query(
            "SELECT declared FROM loom.document_anchors FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND source_uri = {uri:String}"
            " AND tombstoned_at IS NULL",
            parameters={"org": ORG, "ns": indexed.ns, "uri": indexed.uri},
        )
        return {r[0] for r in result.result_rows}

    await _written(indexed)
    anchors = live_anchors()
    await indexed.commit({BILLING: CHARGE.replace("amount + 1", "amount + 2")})
    await indexed.follow()
    (opened,) = (await indexed.marks()).values()
    with indexed.writer():
        await handle_knowledge_delete(
            KnowledgeDeleteInput(org=ORG, namespace=indexed.ns, source_uri=indexed.uri)
        )
        assert (await indexed.marks(), live_anchors()) == ({}, set())
        out = await handle_knowledge_restore(
            KnowledgeRestoreInput(org=ORG, namespace=indexed.ns, source_uri=indexed.uri)
        )
    assert out.restored
    (mark,) = (await indexed.marks()).values()
    assert (mark.mark_id, mark.open, mark.closed_how) == (opened.mark_id, True, "")
    assert [p["state"] for p in mark.parts] == ["changed"]
    assert live_anchors() == anchors


async def test_a_move_keeps_the_open_mark_open_and_the_anchors_at_their_commits(
    indexed: Anchored, ch_client: Any
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeMoveInput
    from server.knowledge.app.move import handle_knowledge_move
    from server.knowledge.store import document_marks

    def anchored_at(ns: str) -> dict[str, str]:
        result = ch_client.query(
            "SELECT declared, anchored_commit FROM loom.document_anchors FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
            " AND tombstoned_at IS NULL",
            parameters={"org": ORG, "ns": ns, "uri": indexed.uri},
        )
        return dict(result.result_rows)

    await _written(indexed)
    changed = await indexed.commit({BILLING: CHARGE.replace("amount + 1", "amount + 2")})
    await indexed.follow()
    (opened,) = (await indexed.marks()).values()
    before = anchored_at(indexed.ns)
    dest = f"{indexed.ns}-moved"
    with indexed.writer(dest):
        await handle_knowledge_move(
            KnowledgeMoveInput(
                org=ORG, namespace=indexed.ns, to_namespace=dest, source_uris=[indexed.uri]
            )
        )
    assert await indexed.marks() == {}
    (episode,) = await episodes(ORG, indexed.ns, indexed.uri)
    assert (episode.mark_id, episode.open, episode.closed_how) == (opened.mark_id, False, "moved")
    arrived = await document_marks.open_of_documents(ORG, [(dest, indexed.uri)])
    (mark,) = arrived[(dest, indexed.uri)]
    assert (mark.open, mark.first_commit, mark.section_path[-1]) == (True, changed, "Billing")
    assert [(p["state"], p["latest_commit"]) for p in mark.parts] == [("changed", changed)]
    assert anchored_at(dest) == before


async def test_code_refresh_with_wait_answers_with_marks_current(
    indexed: Anchored, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code.refresh` with `wait`: the section's mark names the pushed commit when the
    refresh returns, with no worker pass in between."""
    import server.code.app.index.ingest_pass as ingest_pass
    from server.code.api.models_ingest import CodeRefreshInput
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.app.ingest import handle_code_refresh
    from server.settings import settings
    from tests.integration._indexed_repo import index_commit

    await _written(indexed)
    pushed = indexed.repo.commit({BILLING: CHARGE.replace("amount + 1", "amount + 2")})

    async def ingest(org: str = "", namespace: str = "") -> CodeIngestResult:
        # the refresh's ingest pass, as `index_commit` stands in for it in this file
        await index_commit(org, namespace, indexed.repo, pushed, [BILLING])
        return CodeIngestResult(commits=1, head=pushed)

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(ingest_pass, "run_pass", ingest)
    with indexed.writer():
        out = await handle_code_refresh(
            CodeRefreshInput(org=ORG, namespace=indexed.trunk, wait=True)
        )
    assert (out.triggered, out.head_after) == (True, pushed)
    (mark,) = (await indexed.marks()).values()
    assert [(p["state"], p["latest_commit"]) for p in mark.parts] == [("changed", pushed)]


async def test_a_write_row_read_back_compares_every_field(
    indexed: Anchored, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The episode, open-mark and event rows a pass builds for a body change read back
    from ClickHouse equal, column by column."""
    from server.knowledge.store import document_marks

    built: dict[str, list[dict[str, Any]]] = {}
    insert = document_marks.insert

    async def recorded(table: str, rows: Any, **kw: Any) -> None:
        built.setdefault(table, []).extend(rows)
        await insert(table, rows, **kw)

    monkeypatch.setattr(document_marks, "insert", recorded)
    await _written(indexed)
    await indexed.commit({BILLING: CHARGE.replace("amount + 1", "amount + 2")})
    await indexed.follow()
    assert set(built) == {document_marks.EPISODES, document_marks.OPEN, document_marks.EVENTS}
    for table, rows in built.items():
        for row in rows:
            read = ch_client.query(
                f"SELECT {', '.join(row)} FROM {table} WHERE org = {{org:String}}"
                " AND mark_id = {id:UUID} AND opened_at = {opened:DateTime64(3)}"
                + (" AND version = {v:UInt64}" if "version" in row else " AND event = {e:String}"),
                parameters={
                    "org": ORG,
                    "id": row["mark_id"],
                    "opened": row["opened_at"],
                    "v": row.get("version", 0),
                    "e": row.get("event", ""),
                },
            )
            (back,) = [dict(zip(read.column_names, r, strict=True)) for r in read.result_rows]
            back["mark_id"] = str(back["mark_id"])
            assert back == dict(row), table


GUIDE = "docs/guide.md"
EDITED = CHARGE.replace("amount + 1", "amount + 2")
FIXED = TEXT.replace("with the card.", "with the card; it adds two.")


async def _guide_on_trunk(env: Anchored) -> tuple[str, str]:
    """The repository's guide, anchored to its code, brought over by the documents leg and
    followed once: its (namespace, source_uri)."""
    await env.documents_on()
    await env.bring(await env.commit({GUIDE: TEXT}))
    await env.follow()
    doc = env.repo_doc(GUIDE)
    assert await env.marks(doc) == {}
    return doc


async def test_code_pushed_alone_raises_a_mark(indexed: Anchored) -> None:
    doc = await _guide_on_trunk(indexed)
    pushed = await indexed.commit({BILLING: EDITED})
    await indexed.bring(pushed)
    await indexed.follow()
    marks = await indexed.marks(doc)
    assert set(marks) == {"Billing"}
    assert [(p["state"], p["latest_commit"]) for p in marks["Billing"].parts] == [
        ("changed", pushed)
    ]


async def test_squash_merge_of_code_and_section_raises_no_mark(indexed: Anchored) -> None:
    """The pass waits at the gate until the documents leg brought the merge, whose
    section text anchors at the merge."""
    from server.code.app import memory_links as code
    from server.knowledge.domain.anchor_check import PASS_KEY, PassDetail

    doc = await _guide_on_trunk(indexed)
    await indexed.commit({BILLING: EDITED, GUIDE: FIXED})
    await indexed.follow()
    rows, _ = await code.state_rows_for_keys([PASS_KEY], pairs=[(ORG, indexed.trunk)])
    assert PassDetail.from_json(rows[PASS_KEY][(ORG, indexed.trunk)].get("detail")).gate == (
        "documents"
    )
    await indexed.bring(indexed.head)
    await indexed.follow()
    assert await indexed.marks(doc) == {}


@pytest.mark.parametrize("section_first", [True, False], ids=["section-first", "code-first"])
async def test_rebase_merge_in_either_order_in_one_push_raises_no_mark(
    indexed: Anchored, section_first: bool
) -> None:
    doc = await _guide_on_trunk(indexed)
    commits = [{GUIDE: FIXED}, {BILLING: EDITED}]
    for files in commits if section_first else commits[::-1]:
        await indexed.commit(files)
    await indexed.bring(indexed.head)
    await indexed.follow()
    assert await indexed.marks(doc) == {}


async def test_a_push_of_more_commits_than_one_pass_ingests_still_raises_nothing_for_the_fixed_section(
    indexed: Anchored,
) -> None:
    """Five commits, the code changed in the first and the section fixed in the last,
    indexed two a pass (`code_ingest_max_commits_per_pass = 2`) after the documents leg
    brought the tip: every pass's gate opens, and the section's rows wait at the tip."""
    doc = await _guide_on_trunk(indexed)
    notes = "src/notes.py"
    pushed = [
        {BILLING: EDITED},
        {notes: "NOTE = 1\n"},
        {notes: "NOTE = 2\n"},
        {notes: "NOTE = 3\n"},
        {GUIDE: FIXED},
    ]
    commits = [(indexed.repo.commit(files), list(files)) for files in pushed]
    await indexed.bring(commits[-1][0])
    for i in range(0, len(commits), 2):
        for sha, paths in commits[i : i + 2]:
            await indexed.index(sha, paths)
        await indexed.follow()
        assert await indexed.marks(doc) == {}
    assert indexed.head == commits[-1][0]
