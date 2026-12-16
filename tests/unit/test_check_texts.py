"""`document_checks.check_texts`: a checkout's Markdown parsed as the repository mirror
would parse it, against the trunk's code index, with nothing stored. The registry, the
code index and the stores are the in-memory fakes of `test_anchoring.py`; the caller's
reads and the link targets are faked here."""

from __future__ import annotations

from collections.abc import Collection

import pytest

from server.auth import authz
from server.code.app.repo_scope import Repository
from server.code.domain.index import repo_documents
from server.knowledge.api.models_inspect import CheckTextIn, CheckTextResult
from server.knowledge.app import code_readers, document_checks, link_targets
from server.knowledge.domain import check_rules
from server.knowledge.domain.anchor_grammar import AnchorWarning
from server.knowledge.domain.document_links import TargetHead
from server.knowledge.domain.mark_notes import warning_text
from server.knowledge.domain.md_links import LINKS_MAX
from server.knowledge.store.documents import DocumentRow
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_anchoring import BILLING, ORG, PRIVATE, T0, _doc, _plan, _World
from tests.unit.test_anchoring import world as world  # the registry, index and stores

Address = tuple[str, str]


class _Caller:
    """What the caller reads, which link targets hold a live document, and the rows stored
    at the texts' addresses."""

    def __init__(self) -> None:
        self.reads = {BILLING.code_namespace}
        self.live: set[Address] = set()
        self.stored: dict[str, DocumentRow] = {}  # source_uri -> its row


@pytest.fixture
def caller(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Caller:
    c = _Caller()

    def resolve(org: str, ref: str) -> Repository | None:
        return next((r for r in world.repos.values() if ref in (r.name, r.code_namespace)), None)

    async def reach(org: str, namespace: str, role: authz.Role) -> bool:
        return namespace in c.reads

    async def readable(org: str, targets: Collection[Address]) -> set[Address]:
        return {t for t in targets if t[0] in c.reads}

    async def heads(org: str, targets: Collection[Address]) -> dict[Address, TargetHead]:
        return {t: TargetHead(1, "", "-", deleted=False) for t in targets if t in c.live}

    async def stored(
        org: str, namespace: str, uris: list[str], *, include_superseded: bool
    ) -> list[DocumentRow]:
        return [c.stored[u] for u in uris if u in c.stored]

    monkeypatch.setattr(code_readers, "resolve_repository", resolve)
    monkeypatch.setattr(document_checks, "get_many_by_uris", stored)
    monkeypatch.setattr(code_readers, "row_reach", reach)
    monkeypatch.setattr(code_readers, "repositories_by_id", lambda org: dict(world.repos))
    monkeypatch.setattr(link_targets, "readable", readable)
    monkeypatch.setattr(link_targets, "heads", heads)
    return c


def _text(content: str, path: str = "docs/guide.md", repo: str = BILLING.name) -> CheckTextIn:
    return CheckTextIn(repo=repo, repo_path=path, content=content)


async def _check(*texts: CheckTextIn) -> list[CheckTextResult]:
    return (await document_checks.check_texts(ORG, texts)).results


async def test_unknown_and_unreadable_repositories_answer_alike(
    world: _World, caller: _Caller
) -> None:
    """Fails when the answer for a repository the caller cannot read differs in any field
    from the one for a name no repository has: it would confirm the repository exists."""
    text = "# Guide\n\n<!-- loom:covers src/billing.py -->\n"
    unknown, unreadable, known = await _check(
        _text(text, repo="acme/nothing"), _text(text, repo=PRIVATE.name), _text(text)
    )
    assert unknown.model_dump(exclude={"repo"}) == unreadable.model_dump(exclude={"repo"})
    assert (unreadable.repo, unreadable.known, unreadable.selected) == (PRIVATE.name, False, False)
    (warning,) = unreadable.warnings
    assert warning.code == "repository_unknown"
    assert warning.text == warning_text(AnchorWarning("repository_unknown"))
    assert (unreadable.anchors, unreadable.links_broken, unreadable.indexed_commit) == ([], [], "")
    assert known.known and known.anchors


async def test_selected_follows_the_repositorys_document_paths(
    world: _World, caller: _Caller
) -> None:
    world.options[BILLING.repo_id] = repo_documents.Options(enabled=True, paths=("docs/**",))
    inside, outside = await _check(_text("# A\n"), _text("# B\n", path="README.md"))
    assert (inside.selected, outside.selected) == (True, False)
    assert inside.indexed_commit == world.heads[BILLING.repo_id]

    world.options[BILLING.repo_id] = repo_documents.Options(enabled=False, paths=("docs/**",))
    (off,) = await _check(_text("# A\n"))
    assert (off.known, off.selected) == (True, False)


async def test_anchors_carry_glob_re2_and_declared_path(world: _World, caller: _Caller) -> None:
    """Fails when the CLI cannot tell whether a broken anchor resolves once the branch
    merges: it needs the file a declaration names and a glob's pattern."""
    text = (
        "# Guide\n\n## Billing\n\n"
        "<!-- loom:covers src/billing.py#charge src/gone.py lib/** -->\n\nText.\n"
    )
    (result,) = await _check(_text(text))
    by = {a.anchor.declared: a for a in result.anchors}
    assert set(by) == {"src/billing.py#charge", "src/gone.py", "lib/**"}
    charge = by["src/billing.py#charge"]
    assert (charge.declared_path, charge.glob_re2, charge.finding) == ("src/billing.py", "", "")
    assert (charge.section, charge.anchor.state, charge.anchor.code_details) == (
        "Billing",
        "fresh",
        True,
    )
    gone = by["src/gone.py"]
    assert (gone.declared_path, gone.anchor.state, gone.finding) == (
        "src/gone.py",
        "missing",
        "anchor_broken",
    )
    glob = by["lib/**"]
    assert (glob.declared_path, glob.anchor.state, glob.finding) == ("", "missing", "anchor_broken")
    assert glob.glob_re2 and glob.glob_re2.startswith("^lib/")
    assert result.warnings == []


async def test_a_pending_automatic_name_is_not_broken(world: _World, caller: _Caller) -> None:
    """Fails when a name written as code reads as broken while the index trails the
    fetched tip: the stored check waits it out, and so must a branch's."""
    world.tips[BILLING.repo_id] = "f" * 40
    (result,) = await _check(_text("# Guide\n\nCall `settle` here.\n"))
    (pending,) = result.anchors
    assert (pending.anchor.channel, pending.anchor.state, pending.finding) == (
        "automatic",
        "pending",
        "",
    )


GUIDE = (
    "# Guide\n\n## Billing setup\n\n<!-- loom:covers src/gone.py -->\n\n"
    "Charge each customer once a month and mail the invoice to the billing contact.\n"
)


def _stored(text: str, path: str = "docs/guide.md", auto_anchors_off: int = 0) -> DocumentRow:
    """The mirror's row of the file at `path`, stored for the check to read."""
    uri = repo_documents.address(BILLING.repo_id, path)
    tags = [repo_documents.KIND_TAG, f"repo:{BILLING.repo_id}"]
    row = _doc(text, source_uri=uri, tags=tags)
    return row.model_copy(update={"auto_anchors_off": auto_anchors_off})


async def test_a_muted_anchor_in_a_renamed_and_edited_section_stays_muted(
    world: _World, caller: _Caller
) -> None:
    """Fails when a section whose heading the branch renames and whose body it edits gets
    a new key in the check, where the mirror's write keeps the key from the stored text:
    the anchor confirmed there while missing would read as broken."""
    stored = _stored(GUIDE)
    world.store(await _plan(stored))
    world.rows = [{**r, "muted_at": T0, "muted_by": "ada"} for r in world.rows]
    caller.stored[stored.source_uri] = stored
    edited = GUIDE.replace("Billing setup", "Monthly billing").replace("contact", "contact today")
    (result,) = await _check(_text(edited))
    (anchor,) = result.anchors
    assert (anchor.section, anchor.anchor.state, anchor.finding) == (
        "Monthly billing",
        "missing",
        "",
    )


async def test_automatic_anchors_turned_off_on_the_stored_row_stay_off(
    world: _World, caller: _Caller
) -> None:
    """Fails when the check of a file whose document has automatic anchors turned off
    finds automatic anchors the mirror's write would not."""
    text = "# Guide\n\nCall `charge` here.\n"
    (on,) = await _check(_text(text))
    assert [a.anchor.channel for a in on.anchors] == ["automatic"]
    stored = _stored(text, auto_anchors_off=1)
    caller.stored[stored.source_uri] = stored
    (off,) = await _check(_text(text))
    assert off.anchors == []


async def test_a_file_anchor_in_a_section_a_marker_turns_off_reads_auto_off(
    world: _World, caller: _Caller
) -> None:
    """Fails when the check reads a file anchor's coverage otherwise than the outline of
    the stored document does: `auto_off` in a section a marker turns automatic anchors
    off in, `file_no_names` where its section cites no name."""
    text = (
        "# Guide\n\n## Billing\n\n<!-- loom:covers src/billing.py -->\n\nIt pays.\n\n"
        "## Refunds\n\n<!-- loom:auto-anchors off -->\n<!-- loom:covers src/refund.py -->\n\n"
        "It refunds.\n"
    )
    (result,) = await _check(_text(text))
    coverage = {a.anchor.declared: a.anchor.coverage_only for a in result.anchors}
    assert coverage == {"src/billing.py": "file_no_names", "src/refund.py": "auto_off"}


async def test_invalid_declarations_are_warned(world: _World, caller: _Caller) -> None:
    text = "# Guide\n\n<!-- loom:covers src/billing.py#not-a-name -->\n"
    (result,) = await _check(_text(text))
    (warning,) = result.warnings
    assert (warning.code, warning.declared, warning.channel) == (
        "bad_syntax",
        "src/billing.py#not-a-name",
        "inline",
    )
    assert warning.text == warning_text(
        AnchorWarning("bad_syntax", "src/billing.py#not-a-name", "inline", "", "bad_name")
    )


async def test_broken_links_name_their_repository_path(world: _World, caller: _Caller) -> None:
    """Fails when a relative link to no document does not name the repository file it
    points at, or when a link into a namespace the caller cannot read reads otherwise
    than one to a missing page."""
    caller.live = {("team", "page.md")}
    text = (
        "# Guide\n\n[a](../design/missing.md) [b](knowledge:team/page.md)\n"
        "[c](knowledge:secret/page.md) [d](knowledge:team/gone.md)\n"
    )
    caller.reads.add("team")
    (result,) = await _check(_text(text))
    assert [(link.link, link.target_path, link.line) for link in result.links_broken] == [
        ("../design/missing.md", "design/missing.md", 3),
        ("knowledge:secret/page.md", "", 4),
        ("knowledge:team/gone.md", "", 4),
    ]
    assert {link.section for link in result.links_broken} == {"Guide"}


async def test_a_markdown_file_at_the_head_is_an_existing_link(
    world: _World, caller: _Caller
) -> None:
    """Fails when a link to a Markdown file the trunk holds reads as broken because the
    mirror stores no document of it, or when a live document of the trunk does."""
    world.files.add("docs/held.md")
    stored = repo_documents.address(BILLING.repo_id, "docs/stored.md")
    caller.live = {(BILLING.code_namespace, stored)}
    text = "# Guide\n\n[h](held.md) [s](stored.md) [m](missing.md)\n"
    (result,) = await _check(_text(text))
    assert [(link.link, link.target_path) for link in result.links_broken] == [
        ("missing.md", "docs/missing.md")
    ]


async def test_links_into_other_namespaces_past_the_bound_are_not_checked(
    world: _World, caller: _Caller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one call reads every target in other namespaces its texts link to (up to
    25,000), or when a link past the stored check's bound reads as broken rather than as
    not checked."""
    monkeypatch.setattr(check_rules, "CROSS_LINKS_MAX", 2)
    caller.reads.add("team")
    asked: list[Address] = []
    readable = link_targets.readable

    async def counted(org: str, targets: Collection[Address]) -> set[Address]:
        asked.extend(targets)
        return await readable(org, targets)

    monkeypatch.setattr(link_targets, "readable", counted)
    first = _text("# A\n\n[a](knowledge:team/a.md) [c](knowledge:team/c.md)\n", path="a.md")
    second = _text("# B\n\n[b](knowledge:team/b.md) [a](knowledge:team/a.md)\n", path="b.md")
    checked = await document_checks.check_texts(ORG, [first, second])
    assert sorted(asked) == [("team", "a.md"), ("team", "b.md")]
    a, b = checked.results
    assert [link.link for link in a.links_broken] == ["knowledge:team/a.md"]
    assert [link.link for link in b.links_broken] == ["knowledge:team/b.md", "knowledge:team/a.md"]
    assert checked.skipped == [
        "document_link_broken: links into other namespaces past the first 2 were not checked; "
        "the count is a floor"
    ]


async def test_a_text_past_the_link_bound_says_its_later_links_were_not_checked(
    world: _World, caller: _Caller
) -> None:
    links = " ".join(f"[p](knowledge:team/p{i}.md)" for i in range(LINKS_MAX + 1))
    checked = await document_checks.check_texts(ORG, [_text(f"# A\n\n{links}\n")])
    (result,) = checked.results
    assert len(result.links_broken) == LINKS_MAX
    assert checked.skipped == [
        f"document_link_broken: 1 document holds more than {LINKS_MAX} links: those past the "
        f"{LINKS_MAX}th were not checked; the count is a floor"
    ]


async def test_check_texts_store_nothing(
    world: _World, caller: _Caller, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch)
    rows_before = list(world.rows)
    await _check(_text("# Guide\n\n<!-- loom:covers src/billing.py src/gone.py -->\n"))
    assert [s for s in ch.calls if s.kind in ("insert", "execute")] == []
    assert (world.records, world.rows) == ({}, rows_before)


async def test_results_keep_the_order_sent_across_repositories(
    world: _World, caller: _Caller
) -> None:
    texts = [
        _text("# A\n", path="a.md"),
        _text("# B\n", path="b.md", repo="acme/nothing"),
        _text("# C\n", path="c.md"),
    ]
    out = await _check(*texts)
    assert [(r.repo_path, r.known) for r in out] == [
        ("a.md", True),
        ("b.md", False),
        ("c.md", True),
    ]
