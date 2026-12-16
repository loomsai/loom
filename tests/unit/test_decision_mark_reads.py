"""What a reader is told of the decisions a document rests on (`decision_mark_reads`): a
decision part's decision and who changed it, and a get's Rests on list, each read in the
reader's scope.

A defect these fail on: a part or an entry naming the key, the scenario or the kind of a
decision its reader cannot read, a failed read served as unreadable or current, an entry
in another state or order than the list declares, the namespace hint missing for a bare
key or offered for a qualified one, or a change credited to a writer the reader may not
know of or to an erased one."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any

import pytest

from server.erasure.domain.scopes import ERASED
from server.knowledge.app import decision_mark_reads
from server.knowledge.app.decision_mark_reads import (
    DecisionPage,
    RestsOnEntries,
    RestsOnRead,
    decision_part_out,
    rests_on_entries,
    rests_on_out,
)
from server.knowledge.domain.decision_links import join_address, split_address
from server.knowledge.domain.document_links import UNVERIFIED, LinkWarning
from server.knowledge.domain.mark_notes import UNREADABLE_SCENARIO
from server.knowledge.domain.marks import Mark, PartChange
from server.knowledge.store.document_links import LinkRow
from server.memory.app import decision_targets
from server.memory.app.decision_targets import KeyState, ReaderView
from server.observability import degradations
from tests.unit._served_marks import decision_change, stored_decision_mark

DOC_NS = "team-arch"
KEPT_AT = datetime(2026, 12, 10, 8, 0)


def addr(c: str, ns: str = "code-shop") -> str:
    return f"{ns}/decision:{c * 16}"


def view(c: str, ns: str = "code-shop", **over: Any) -> tuple[tuple[str, str], ReaderView]:
    """The reader's view of decision `c`: readable, with scenario `Scenario <c>`."""
    fields: dict[str, Any] = {"scenario": f"Scenario {c}", "stage": "decided"}
    return split_address(addr(c, ns)), ReaderView(True, **(fields | over))


def edge(address: str, state: str = "live") -> LinkRow:
    ns, key = split_address(address)
    row: dict[str, Any] = {
        "org": "acme",
        "namespace": DOC_NS,
        "source_uri": "specs/upload.md",
        "kind": "rests_on",
        "edge_id": f"e-{key}",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "actor": "human:dana",
        "declared_by": "frontmatter",
        "target_namespace": ns,
        "target_uri": key,
        "target_key": 1,
        "target_user_id": "-",
        "target_revision": 3,
        "target_sha256": "",
        "state": state,
        "target_revision_now": 4,
        "checked_at": KEPT_AT,
        "tombstoned_at": None,
        "version": 1,
    }
    return row  # type: ignore[return-value]


def left(address: str, departure: Any, successor: str = "") -> tuple[tuple[str, str], KeyState]:
    """The state of a decision that left (`departure`), superseded by key `successor`."""
    ref = split_address(address)
    return ref, KeyState(
        key=ref[1],
        exists=True,
        live=False,
        stage="decided",
        ordinal=2,
        claims="",
        outcome="",
        success=None,
        team_live=False,
        last_user_id="-",
        departure=departure,
        changed_at=KEPT_AT,
        successor_key=split_address(successor)[1] if successor else "",
        lagging=False,
        fingerprint="",
    )


def warn(code: Any, declared: str = "", detail: str = "") -> LinkWarning:
    return LinkWarning(code, "decisions", declared, detail)


def changed(address: str, kind: str, **over: Any) -> PartChange:
    """`address` changed by `kind` on the day the helpers use, with no successor."""
    state = "deleted" if kind in ("retired", "expired") else "revised"
    return decision_change(address, change_kind=kind, state=state, successor="", **over)


def doc_mark(*changes: PartChange) -> Mark:
    return stored_decision_mark(*changes, namespace=DOC_NS)


def test_rests_on_states() -> None:
    """Each declared address in its state with its sentence, in frontmatter order, then
    the warnings that name no address."""
    b2 = addr("2")
    parts = doc_mark(
        decision_change(addr("b"), successor=b2),
        changed(addr("c"), "revised"),
        replace(changed(addr("d"), "outcome_recorded"), worked=True),
        replace(changed(addr("1"), "outcome_recorded"), worked=False),
        changed(addr("6"), "outcome_recorded"),
        changed(addr("e"), "retired"),
        changed(addr("f"), "expired"),
    )
    gone = addr("9", "ops")
    page = DecisionPage(
        dict([*(view(c) for c in "abcd16ef0734852"), view("9", "ops")]),
        dict(
            [
                left(addr("7"), "retired"),
                left(addr("3"), "superseded", successor=b2),
                left(addr("4"), "expired"),
                left(addr("8"), "superseded", successor=b2),
            ]
        ),
    )
    order = [*(addr(c) for c in "abcd16ef0734859"), gone]
    edges = [edge(a) for a in order[:9]] + [edge(a, "deleted") for a in order[9:12]]
    warnings = [
        warn("not_live", addr("8"), "superseded"),
        warn("not_live", addr("5"), "retired"),
        warn("own_namespace_only", addr("9")),
        warn("not_live", gone, "expired"),
        warn("not_a_key", "ADR-12"),
        warn("limit_exceeded", "", "23"),
    ]
    out = rests_on_out(
        RestsOnRead(edges, order, warnings), parts, page, doc_namespace=DOC_NS, hints={}
    )
    kept = "kept by dana (person) on 2026-12-10; its changes do not mark this document"
    assert [(e.state, e.message) for e in out] == [
        ("current", "Current"),
        ("changed", "Changed: superseded by Scenario 2 on 2026-12-14"),
        ("changed", "Changed: revised on 2026-12-14"),
        ("changed", "Changed: outcome recorded: it worked on 2026-12-14"),
        ("changed", "Changed: outcome recorded: it did not work on 2026-12-14"),
        ("changed", "Changed: outcome recorded on 2026-12-14"),
        ("changed", "Changed: withdrawn on 2026-12-14"),
        ("changed", "Changed: expired on 2026-12-14"),
        ("current", "Current"),
        ("kept", f"Withdrawn; {kept}"),
        ("kept", f"Superseded by Scenario 2; {kept}"),
        ("kept", f"Expired; {kept}"),
        ("not_linked", "Not linked: superseded by Scenario 2 before it was named"),
        ("not_linked", "Not linked: withdrawn before it was named"),
        (
            "not_linked",
            "Not linked: a repository or synced document links only decisions in team-arch",
        ),
        ("not_linked", "Not linked: expired before it was named"),
        ("not_linked", "Not linked: ADR-12 is not a decision key"),
        ("not_linked", "Not linked: decisions: names 23 keys; only the first 20 are linked"),
    ]
    assert not any(e.message.endswith("see Possibly stale") for e in out)
    b = out[1]
    assert (b.namespace, b.key, b.declared, b.scenario, b.stage) == (
        "code-shop",
        "decision:" + "b" * 16,
        addr("b"),
        "Scenario b",
        "decided",
    )
    assert (b.changed_kind, b.successor, b.successor_scenario) == ("superseded", b2, "Scenario 2")
    withdrawn, superseded = out[9], out[10]
    assert (withdrawn.changed_kind, withdrawn.kept_by, withdrawn.kept_at) == (
        "retired",
        "human:dana",
        KEPT_AT,
    )
    assert (superseded.changed_kind, superseded.successor, superseded.successor_scenario) == (
        "superseded",
        b2,
        "Scenario 2",
    )
    before = out[12]
    assert (before.reason, before.changed_kind, before.successor) == ("not_live", "superseded", b2)
    assert [e.reason for e in out[13:]] == [
        "not_live",
        "own_namespace_only",
        "not_live",
        "not_a_key",
        "limit_exceeded",
    ]


def test_entries_only_a_warning_names_follow_the_declared_ones() -> None:
    """A parse written while links waited for the upgrade stores a not_linked_yet warning
    per entry and no pair: each is served, in frontmatter order, as written."""
    bare = "decision:" + "6" * 16
    read = RestsOnRead([], [], [warn("not_linked_yet", addr("5")), warn("not_linked_yet", bare)])
    page = DecisionPage(dict([view("5")]))
    out = rests_on_out(read, None, page, doc_namespace=DOC_NS, hints={})
    waiting = "Not linked yet: links start when the server upgrade finishes"
    assert [(e.state, e.message, e.declared) for e in out] == [
        ("not_linked_yet", waiting, addr("5")),
        ("not_linked_yet", waiting, bare),
    ]
    assert (out[0].readable, out[0].scenario) == (True, "Scenario 5")
    assert (out[1].readable, out[1].namespace, out[1].key) == (False, DOC_NS, bare)
    assert read.entries(DOC_NS) == {
        addr("5"): read.warnings[0],
        f"{DOC_NS}/{bare}": read.warnings[1],
    }


def test_a_left_decision_is_said_to_have_left_only_to_its_reader() -> None:
    """N2.6: a not_live entry the reader cannot read reads as any key it cannot find, and a
    readable one names an unreadable successor as one it cannot read."""
    b2 = addr("2")
    states = dict([left(addr("8"), "superseded", successor=b2)])
    read = RestsOnRead([], [addr("8")], [warn("not_live", addr("8"), "superseded")])
    (hidden,) = rests_on_out(read, None, DecisionPage({}, states), doc_namespace=DOC_NS, hints={})
    assert (hidden.state, hidden.reason, hidden.changed_kind) == ("not_linked", "unknown", "")
    assert hidden.message == "Not linked: not found in code-shop, or not readable."
    (shown,) = rests_on_out(
        read, None, DecisionPage(dict([view("8")]), states), doc_namespace=DOC_NS, hints={}
    )
    assert shown.message == f"Not linked: superseded by {UNREADABLE_SCENARIO} before it was named"
    assert (shown.successor, shown.successor_scenario) == ("", UNREADABLE_SCENARIO)


def test_unknown_bare_key_carries_the_reader_hint() -> None:
    """AC10: a bare key names the namespaces its reader reads that hold it, else how to
    name another; a qualified key gets no hint."""
    bare = "decision:" + "3" * 16
    home = f"{DOC_NS}/{bare}"
    read = RestsOnRead([], [home], [warn("unknown", bare)])

    def message(hints: Any) -> str:
        (e,) = rests_on_out(read, None, DecisionPage(), doc_namespace=DOC_NS, hints=hints)
        assert (e.state, e.reason, e.declared) == ("not_linked", "unknown", bare)
        return e.message

    lead = "Not linked: not found in team-arch, or not readable."
    assert message({bare: ("code-shop",)}) == f"{lead} Write code-shop/{bare}."
    generic = f"{lead} If it is in another namespace, write <namespace>/{bare}."
    assert message({bare: ()}) == generic
    assert message(None) == generic
    qualified = RestsOnRead([], [addr("3")], [warn("unknown", addr("3"))])
    (e,) = rests_on_out(qualified, None, DecisionPage(), doc_namespace=DOC_NS, hints={})
    assert e.message == "Not linked: not found in code-shop, or not readable."


def test_unverified_entry_says_access_was_not_checked() -> None:
    def message(detail: str) -> str:
        read = RestsOnRead([], [addr("3")], [warn("unknown", addr("3"), detail)])
        (e,) = rests_on_out(read, None, DecisionPage(), doc_namespace=DOC_NS, hints={})
        return e.message

    assert message(UNVERIFIED) == (
        "Not linked: Loom could not check access to code-shop for this revision. Saving its "
        "text again links it when whoever saves can read code-shop."
    )
    assert message("") == "Not linked: not found in code-shop, or not readable."


def test_a_failed_read_serves_unread_entries() -> None:
    """A live edge, or a decision that left before it was named, whose decisions could not
    be read is unread: never current, unreadable or a key Loom cannot find."""
    read = RestsOnRead(
        [edge(addr("a")), edge(addr("b"))],
        [addr("a"), addr("b"), addr("8")],
        [warn("not_live", addr("8"), "superseded")],
    )
    out = rests_on_out(read, None, DecisionPage(read=False), doc_namespace=DOC_NS, hints={})
    assert len(out) == 3
    for e in out:
        assert (e.state, e.readable, e.namespace, e.key, e.declared, e.scenario) == (
            "unread",
            False,
            "",
            "",
            "",
            "",
        )
        assert e.message == "Couldn't read this decision just now; try again."


def test_an_unreadable_entry_names_nothing() -> None:
    m = doc_mark(changed(addr("a"), "retired"))
    read = RestsOnRead([edge(addr("a"))], [addr("a")], [])
    (e,) = rests_on_out(read, m, DecisionPage(), doc_namespace=DOC_NS, hints={})
    assert e.model_dump(exclude_defaults=True) == {
        "state": "unreadable",
        "readable": False,
        "message": "A decision you can't read",
    }


def test_an_unreadable_part_serves_no_kind() -> None:
    """N2.6: the kind of a change is read in the reader's scope like its text."""
    m = doc_mark(changed(addr("c"), "revised"), changed(addr("f"), "retired"))
    page = DecisionPage(dict([view("c", outcome="Retry each part after 5 s.")]))
    c, f = (decision_part_out(page.served(p, DOC_NS)) for p in m.parts)
    assert (c.readable, c.change_kind, c.scenario, c.outcome) == (
        True,
        "revised",
        "Scenario c",
        "Retry each part after 5 s.",
    )
    assert (c.namespace, c.key, c.version_seen, c.version_now) == (
        "code-shop",
        "decision:" + "c" * 16,
        3,
        4,
    )
    assert f.model_dump() == {
        "readable": False,
        "unread": False,
        "namespace": "",
        "key": "",
        "change_kind": "",
        "changed_at": None,
        "scenario": "",
        "outcome": "",
        "worked": None,
        "successor": "",
        "successor_readable": False,
        "successor_scenario": "",
        "version_seen": 0,
        "version_now": 0,
        "changed_by": "",
    }


def test_changed_by_names_who_made_the_change() -> None:
    """The successor's writer for a superseded part whose successor its reader reads, the
    decision's own writer for a revision or an outcome; no one otherwise, nor a writer a
    user erasure removed."""
    m = doc_mark(
        decision_change(addr("a"), successor=addr("2")),
        changed(addr("b"), "revised"),
        changed(addr("c"), "retired"),
        decision_change(addr("d"), successor=addr("3")),
        changed(addr("e"), "revised"),
        changed(addr("f"), "revised"),
    )
    page = DecisionPage(
        dict(
            [
                view("a", writer="human:bob"),
                view("2", writer="human:alice"),
                view("b", writer="process:ci-bot"),
                view("c", writer="human:carol"),
                view("d", writer="human:dave"),
                (split_address(addr("3")), ReaderView(False)),
                view("f", writer=ERASED),
            ]
        )
    )
    served = [page.served(p, DOC_NS) for p in m.parts]
    assert [d.changed_by for d in served] == ["alice (person)", "ci-bot (agent)", "", "", "", ""]
    assert served[3].successor_scenario == UNREADABLE_SCENARIO and served[3].successor == ""
    assert not served[4].readable


def test_a_key_printed_bare_in_its_own_namespace() -> None:
    m = doc_mark(decision_change(addr("a", DOC_NS), successor=addr("2", DOC_NS)))
    page = DecisionPage(dict([view("a", DOC_NS), view("2", DOC_NS)]))
    d = page.served(m.parts[0], DOC_NS)
    assert (d.printed, d.successor_printed) == ("decision:" + "a" * 16, "decision:" + "2" * 16)
    assert d.successor == addr("2", DOC_NS)


async def test_page_decisions_reads_views_and_the_successors_of_departed_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[list[tuple[str, str]]] = []

    async def reader_view(_org: str, refs: Any, **_k: Any) -> dict[Any, ReaderView]:
        asked.append(list(refs))
        return {r: ReaderView(True, scenario=r[1]) for r in refs}

    async def key_states(_org: str, ns: str, keys: Any, **_k: Any) -> dict[str, KeyState]:
        return {k: left(join_address(ns, k), "superseded", successor=addr("2"))[1] for k in keys}

    monkeypatch.setattr(decision_targets, "reader_view", reader_view)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    m = doc_mark(decision_change(addr("a"), successor=addr("b")))
    page = await decision_mark_reads.page_decisions(
        "acme", [m], [split_address(addr("c"))], departed=[split_address(addr("8"))]
    )
    assert asked == [
        [split_address(addr(c)) for c in "abc"],
        [split_address(addr("2"))],
    ]
    assert page.read and set(page.views) == {split_address(addr(c)) for c in "abc2"}
    assert page.states[split_address(addr("8"))].successor_key == "decision:" + "2" * 16
    assert await decision_mark_reads.page_decisions("acme", []) is decision_mark_reads.NO_DECISIONS


async def test_a_failed_hint_read_leaves_the_generic_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("clickhouse is away")

    monkeypatch.setattr(decision_targets, "namespace_hints", fails)
    degradations.begin()
    bare = "decision:" + "3" * 16
    hinted = [warn("unknown", bare)]
    assert await decision_mark_reads.namespace_hints("acme", hinted, doc_namespace=DOC_NS) is None
    assert degradations.current() == ["knowledge: decision_hints_unread (ConnectionError)"]
    qualified = [warn("unknown", addr("3"))]
    assert await decision_mark_reads.namespace_hints("acme", qualified, doc_namespace=DOC_NS) == {}


def test_rests_on_entries_are_the_records_decisions_pairs_and_warnings() -> None:
    """Fails when the list takes a replaces link or warning of the record for a decision."""
    replaced = {"code": "replaces_unknown", "key": "replaces", "declared": "old.md", "detail": ""}
    row: Any = {
        "fm_links": [("replaces", "docs/old.md"), ("decisions", addr("a"))],
        "link_warnings": json.dumps([replaced, asdict(warn("unknown", addr("b")))]),
    }
    assert rests_on_entries(row) == RestsOnEntries([addr("a")], [warn("unknown", addr("b"))])
    assert rests_on_entries(None) is None


def test_departed_names_not_live_keys_and_kept_edges() -> None:
    bare = "decision:" + "9" * 16
    m = doc_mark(changed(addr("e"), "retired"))
    read = RestsOnRead(
        [edge(addr("7"), "deleted"), edge(addr("e"), "deleted"), edge(addr("a"))],
        [],
        [warn("not_live", bare, "retired"), warn("not_live", addr("8"), "expired")],
    )
    assert read.departed(m, DOC_NS) == [
        (DOC_NS, bare),
        split_address(addr("8")),
        split_address(addr("7")),
    ]
