"""The switches of automatic anchors as their setters store them: the document's sticky
flag, a repository's options, a namespace's rules (written and focused only when they
change, behind their lease; a default repository named again by another of its names is
written and not focused), the body-marks reflag once a changed option has settled, and
the focus items an erasure scrubs."""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app import repo_admin
from server.code.domain.index import repo_documents
from server.core.errors import ValidationError
from server.erasure.store.steps_living_documents import _cursor_scrubbed
from server.knowledge.app.mark_writes import MarkWrites
from server.knowledge.domain import marks
from server.knowledge.store import document_marks, document_rules, documents
from server.knowledge.store.document_marks import DocIdentity
from tests.unit import code_registry_fake

T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
# The code registry's one repository, read by the real `shown_reference`.
BILLING = code_registry_fake.entry(
    "acme-billing", "acme/billing", "https://git.example/acme/billing.git"
)
BILLING_ID = code_registry_fake.repo_id(BILLING)


def _row(**fields: Any) -> documents.DocumentRow:
    base = {
        "org": "acme",
        "namespace": "docs",
        "source_uri": "doc://a.md",
        "doc_id": "d1",
        "title": "A",
        "content": "# A\n",
        "version": 1,
        "ingested_at": T0,
    }
    return documents.DocumentRow(**(base | fields))


def test_a_text_write_carries_the_documents_switch_and_names_the_row_it_replaces() -> None:
    prior = _row(auto_anchors_off=1)
    address = {
        "org": "acme",
        "namespace": "docs",
        "source_uri": "doc://a.md",
        "version": 2,
        "content": "# B\n",
    }
    row = documents.build_document_row(prior=prior, **address)
    assert row["auto_anchors_off"] == 1
    assert documents.build_document_row(prior=None, **address)["auto_anchors_off"] == 0
    with pytest.raises(TypeError, match="prior=None for a new address"):
        documents.build_document_row(**address)


def test_the_repository_options_keep_the_anchor_switches_and_read_old_details() -> None:
    options = repo_documents.Options(auto_anchors=False, body_marks="label")
    assert repo_documents.parse(options.detail()) == options
    old = repo_documents.parse(json.dumps({"enabled": True, "paths": ["**/*.md"]}))
    assert old is not None
    assert (old.auto_anchors, old.body_marks) == (True, "demote")
    assert old.auto_anchor_exclude == repo_documents.DEFAULT_AUTO_ANCHOR_EXCLUDE


def test_the_documents_digest_holds_what_the_leg_reads_and_no_switch() -> None:
    # N-1 hashes the three-key detail: the same option must give N's digest.
    n_minus_1_detail = {"enabled": True, "paths": ["**/*.md"], "link_template": ""}
    selection = json.dumps(n_minus_1_detail, sort_keys=True)
    n_minus_1 = hashlib.sha256((selection + "rules").encode()).hexdigest()[:16]
    switched = repo_documents.Options(
        enabled=True,
        auto_anchors=False,
        auto_anchor_exclude=("docs/**",),
        body_marks="label",
        auto_anchors_set_by="human:bea",
    )
    assert switched.digest("rules") == repo_documents.Options(enabled=True).digest("rules")
    assert switched.digest("rules") == n_minus_1


def test_an_exclusion_is_stored_in_the_form_loom_reads_and_a_bad_one_refused() -> None:
    assert repo_admin._exclusions(["/docs/adr/", "docs/adr/**"]) == ("docs/adr/**",)
    assert repo_admin._exclusions(None) is None
    with pytest.raises(ValidationError, match=r"auto_anchor_exclude: '\.\./x' is not a glob") as e:
        repo_admin._exclusions(["../x"])
    assert e.value.extra["reason"] == "parent_path"


def test_a_changed_switch_records_its_setter_and_body_marks_alone_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setter is stored case-folded, as a user erasure matches it."""
    from server.memory.app import provenance

    monkeypatch.setattr(provenance, "writer_actor", lambda: "human:Bea")
    stored = repo_documents.Options()
    off = repo_admin._anchor_switches(stored, auto_anchors=False, exclude=None, body_marks=None)
    assert (off.auto_anchors, off.auto_anchors_set_by) == (False, "human:bea")
    assert off.auto_anchors_set_at
    label = repo_admin._anchor_switches(stored, auto_anchors=None, exclude=None, body_marks="label")
    assert (label.body_marks, label.auto_anchors_set_by) == ("label", "")
    reordered = repo_admin._anchor_switches(
        stored,
        auto_anchors=None,
        exclude=stored.auto_anchor_exclude[::-1],
        body_marks=None,
    )
    assert reordered == stored  # the same exclusions in another order change nothing


def test_a_namespaces_first_rules_row_carries_its_key_and_a_later_one_keeps_the_rest() -> None:
    now = datetime(2026, 1, 2, tzinfo=UTC)
    first = document_rules.rules_row(
        "o", "ns", None, document_auto_anchors=0, updated_by="u", updated_at=now
    )
    assert (first["org"], first["namespace"], first["agent"]) == ("o", "ns", "-")
    later = document_rules.rules_row("o", "ns", first, document_repo="r1", updated_at=now)
    assert (later["document_auto_anchors"], later["document_repo"]) == (0, "r1")
    assert later["version"] > first["version"]


def _open_body_mark(**row: Any) -> document_marks.OpenMarkRow:
    change = marks.PartChange(
        key="a1",
        kind="symbol",
        channel="automatic",
        declared="charge",
        state="changed",
        change_kind="body",
        commit="c" * 40,
        author="ada",
        place=None,
        was=None,
        repo_id="0123456789",
        code_namespace="acme-billing",
        row_version=1,
    )
    mark = marks.raise_parts(
        None,
        [change],
        namespace="docs",
        source_uri="doc://a.md",
        cause="code",
        section_key="s1",
        section_path=("A",),
        section_sha256="h",
        at=T0,
        mark_id="m1",
    )
    assert mark is not None
    whose = document_marks.DocRow("acme", DocIdentity("-", "-", "-"), "ada", {}, 7)
    return {**document_marks.open_row(mark, whose), **row}  # type: ignore[typeddict-item]


def test_a_reflag_writes_only_a_flag_that_changes() -> None:
    row = _open_body_mark()
    writes = MarkWrites()
    identity = DocIdentity("-", "-", "-")
    demote = {"0123456789": "demote"}
    assert not writes.reflag("acme", identity, row, actor="worker:x", body_marks=demote)  # type: ignore[arg-type]
    label = {"0123456789": "label"}
    assert writes.reflag("acme", identity, row, actor="worker:x", body_marks=label)  # type: ignore[arg-type]
    (t,) = writes.transitions
    assert t.before == t.after and t.body_marks == label
    assert writes.raised == 0 and not writes.cleared


def test_an_erasure_drops_a_namespaces_focus_and_blanks_a_position_it_names() -> None:
    def erased(ns: str, uri: str) -> bool:
        return ns == "gone" or (ns, uri) == ("docs", "doc://secret.md")

    item = {"namespace": "gone", "after": None, "since": ""}
    assert _cursor_scrubbed("focus/acme/n/1", item, erased) == ""
    scoped = {"repo_id": "0123456789", "after": ["docs", "doc://secret.md"], "since": ""}
    kept = json.loads(_cursor_scrubbed("focus/acme/r/2", scoped, erased) or "{}")
    assert kept["after"] == ["docs", ""]
    other = {"repo_id": "0123456789", "after": ["docs", "doc://a.md"], "since": ""}
    assert _cursor_scrubbed("focus/acme/r/3", other, erased) is None


class _Rules:
    """A namespace's stored rules row, the rules lease and the focus items asked for,
    over a code registry that holds `BILLING`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from server.knowledge.app import anchor_reconcile, writes
        from server.knowledge.app import document_rules as app

        self.row: document_rules.RulesRow | None = None
        self.held = True
        self.written: list[document_rules.RulesRow] = []
        self.focused: list[str] = []
        self.readable: dict[str, Any] = {}

        async def read(org: str, namespaces: Any) -> dict[str, document_rules.RulesRow]:
            return {"docs": self.row} if self.row is not None else {}

        async def write(row: document_rules.RulesRow) -> None:
            self.written.append(row)
            self.row = row

        @contextlib.asynccontextmanager
        async def holding(name: str, **kw: Any) -> AsyncIterator[bool]:
            yield self.held

        async def focus(org: str, *, namespace: str = "", **kw: Any) -> None:
            self.focused.append(namespace)

        async def readable_repo(org: str, ref: str) -> Any:
            return self.readable.get(ref)

        code_registry_fake.configure(monkeypatch, BILLING)
        identity = {"agent": "-", "user_id": "bea", "session_id": "-"}
        monkeypatch.setattr(document_rules, "read", read)
        monkeypatch.setattr(document_rules, "write", write)
        monkeypatch.setattr(app.leases, "holding", holding)
        monkeypatch.setattr(anchor_reconcile, "focus", focus)
        monkeypatch.setattr(writes, "authorship_of", lambda **kw: identity)
        monkeypatch.setattr(app, "readable_repo", readable_repo)
        monkeypatch.setattr(app, "repositories_by_id", lambda org: {})

    async def set(self, **change: Any) -> Any:
        from server.knowledge.app import document_rules as app

        named = {"document_repo": None, "document_auto_anchors": None} | change
        rules = await app.rules_change("acme", **named, protected_prefixes=None)
        assert rules is not None
        return await app.set_namespace_rules(
            "acme", "docs", rules, actor="human:bea", channel="dashboard"
        )


async def test_a_namespaces_rules_are_written_and_focused_only_when_they_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.repo_scope import Repository

    rules = _Rules(monkeypatch)
    on = await rules.set(document_auto_anchors=True)  # a fresh namespace has them on
    assert (on.document_auto_anchors, rules.written, rules.focused) == (True, [], [])
    off = await rules.set(document_auto_anchors=False)
    assert (off.document_auto_anchors, off.auto_anchors_set_by) == (False, "human:bea")
    assert rules.row is not None and rules.row["auto_anchors_channel"] == "dashboard"
    assert rules.row["user_id"] == "bea" and rules.focused == ["docs"]
    await rules.set(document_auto_anchors=False)
    assert (len(rules.written), rules.focused) == (1, ["docs"])
    rules.readable["acme/billing"] = Repository(BILLING_ID, "acme/billing", "acme-billing")
    out = await rules.set(document_repo="acme/billing")
    assert (out.document_repo, out.document_repo_ref) == (BILLING_ID, "acme/billing")
    # the switch's setter stays the one who switched it
    assert rules.row["auto_anchors_set_at"] == off.auto_anchors_set_at
    assert (len(rules.written), rules.focused) == (2, ["docs", "docs"])


async def test_a_default_repository_named_again_by_another_name_is_written_and_not_focused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a set that names the repository the row already holds leaves a stored
    reference of another spelling in place, starts a reconcile wave or asks whether the
    change may close marks: the repository did not change."""
    from server.code.app.repo_scope import Repository
    from server.knowledge.app import document_rules as app

    judged: list[str] = []

    async def judge_scope_change(org: str, *, act: str, **kw: Any) -> None:
        judged.append(act)

    rules = _Rules(monkeypatch)
    monkeypatch.setattr(app, "judge_scope_change", judge_scope_change)
    billing = Repository(BILLING_ID, "acme/billing", "acme-billing")
    rules.readable = {"acme/billing": billing, "acme-billing": billing}
    rules.row = document_rules.rules_row(
        "acme",
        "docs",
        None,
        document_repo=BILLING_ID,
        document_repo_ref="ci/made-up@git.example/acme",
        updated_at=T0,
    )
    out = await rules.set(document_repo="acme/billing")
    assert (out.document_repo, out.document_repo_ref) == (BILLING_ID, "acme/billing")
    [written] = rules.written
    assert (written["document_repo"], written["document_repo_ref"]) == (BILLING_ID, "acme/billing")
    assert (rules.focused, judged) == ([], [])
    # the name the row already holds writes nothing; another name of the registry does
    await rules.set(document_repo="acme/billing")
    assert len(rules.written) == 1
    await rules.set(document_repo="acme-billing")
    assert [r["document_repo_ref"] for r in rules.written] == ["acme/billing", "acme-billing"]
    assert (rules.focused, judged) == ([], [])
    # another repository, or none, is a change of scope
    await rules.set(document_repo="")
    assert (rules.focused, judged) == (["docs"], ["document_repo"])


async def test_the_rules_refuse_an_unreadable_repository_and_wait_on_a_busy_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import OverloadedError
    from server.knowledge.app import document_rules as app

    rules = _Rules(monkeypatch)
    with pytest.raises(ValidationError, match="document_repo: acme/secret is unknown") as e:
        await rules.set(document_repo="acme/secret")
    assert e.value.to_detail()["reason"] == "repository_unknown"
    unnamed = {"document_repo": None, "document_auto_anchors": None, "protected_prefixes": None}
    assert await app.rules_change("acme", **unnamed) is None
    rules.held = False
    with pytest.raises(OverloadedError) as busy:
        await rules.set(document_auto_anchors=False)
    assert busy.value.to_detail()["reason"] == "rules_busy"
    assert rules.written == []


def test_body_marks_are_reflagged_once_the_changed_option_has_settled() -> None:
    """A process may write marks under the option it read up to BODY_MARKS_TTL_S ago: the
    reflag waits until none can, then runs once, until its option is applied."""
    from server.knowledge.app import anchor_pass
    from server.knowledge.domain.anchor_check import PassDetail

    key = ("acme", "acme-billing")
    settle_ns = anchor_pass.BODY_MARKS_SETTLE_S * 1_000_000_000
    entry = {"detail": repo_documents.Options(body_marks="label").detail(), "version": 10}

    def work(now_ns: int, applied: str = "") -> anchor_pass._Work:
        detail = PassDetail(body_marks=applied) if applied else PassDetail.EMPTY
        return anchor_pass._Work({key: detail}, {}, {}, {key: entry}, now_ns)  # type: ignore[dict-item]

    assert work(10 + settle_ns - 1).body_marks_due(key) is None
    assert work(10 + settle_ns).body_marks_due(key) == "label"
    assert work(10 + settle_ns, applied="label").body_marks_due(key) is None
    assert work(10 + settle_ns).body_marks_due(("acme", "elsewhere")) is None  # the default


async def test_the_body_marks_refresh_reflags_each_open_code_mark_under_its_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every page of the repository's open marks is reflagged; a document busy on any
    page leaves the option to apply again next pass."""
    from server.knowledge.app import anchor_pass, mark_writes

    code = _open_body_mark()
    other = {**code, "cause": "source", "mark_id": "m2"}
    waves: list[mark_writes.WavePlan] = []
    busy: list[tuple[str, str]] = []

    async def open_key_pages(org: str, repo_id: str) -> Any:
        yield [("docs", "doc://a.md")]
        yield [("docs", "doc://b.md")]

    async def open_rows(org: str, keys: Any) -> list[Any]:
        return [code, other] if keys == [("docs", "doc://a.md")] else []

    async def options(org: str, repo_ids: Any) -> dict[str, str]:
        return {rid: "demote" for rid in repo_ids}

    async def each_wave(org: str, keys: Any, plan: Any) -> list[Any]:
        waves.append(await plan(list(keys)))
        return [k for k in keys if k in busy]

    monkeypatch.setattr(document_marks, "open_key_pages", open_key_pages)
    monkeypatch.setattr(document_marks, "open_rows_of_documents", open_rows)
    monkeypatch.setattr(mark_writes, "body_marks_of", options)
    monkeypatch.setattr(mark_writes, "for_each_claimed_wave", each_wave)
    assert await anchor_pass.body_marks_refresh("acme", "0123456789", "label")
    ((t,), ()) = [w.marks.transitions for w in waves]
    assert (t.after.mark_id, t.body_marks) == ("m1", {"0123456789": "label"})
    busy.append(("docs", "doc://b.md"))
    assert not await anchor_pass.body_marks_refresh("acme", "0123456789", "label")
