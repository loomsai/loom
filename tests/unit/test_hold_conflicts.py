"""What a legal hold keeps that its sources' retention would delete now: a source target
counts its governance row's pending count, a document target counts when its head is past
the retention of a source its tags name, and a document under the same hold's source
target is counted once. The hold answers carry the count, and a failed count leaves it
null without failing the answer. legal_holds loads governance only inside its handlers."""

from __future__ import annotations

import ast
import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.api.models_legal_holds import (
    HoldConflicts,
    HoldTargetInput,
    KnowledgeLegalHoldPlaceInput,
)
from server.knowledge.app import document_state, legal_holds, source_governance
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_controls as store_controls
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import source_rules as store_rules
from server.knowledge.store import sources as sources_store
from server.knowledge.store.source_governance import DeferredRule, StoredState
from server.observability import degradations
from tests.unit.legal_holds_fake import NS, ORG, HoldsWorld
from tests.unit.legal_holds_fake import world as world  # the fixture

NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]
SIDS = {
    "calls": "11111111-2222-4333-8444-555555555555",
    "drive": "22222222-3333-4444-8555-666666666666",
}


def _head(days_old: float, source: str = "calls") -> HeadFacts:
    md = {
        "source_modified_at": (NOW - timedelta(days=days_old)).isoformat(),
        "source_item_type": "meeting_transcript",
    }
    return HeadFacts(1, False, None, "-", "d1", 1, md, (f"source:{source}",))


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The reads hold_conflicts sends: each namespace's heads, then the sources, controls
    and governance rows of every namespace at once; each is logged in `sent`. Every
    namespace holds the same two sources."""
    state: dict[str, Any] = {
        "heads": {},
        "retention": {"calls": 30, "drive": 0},
        "pending": {"calls": 214},
        "rule_deferred": {},  # namespace -> [DeferredRule] deferred for a rule
        "rules": set(),  # (namespace, name, source id, rule id) of each active rule
        "sent": [],
    }

    async def head_facts(org: str, namespace: str, keys: Any) -> dict[str, HeadFacts]:
        state["sent"].append("heads")
        return {k: state["heads"][k] for k in keys if k in state["heads"]}

    async def active_sources_in(org: str, namespaces: Any, **_: Any) -> list[KnowledgeSource]:
        state["sent"].append("sources")
        return [
            KnowledgeSource(org=org, namespace=ns, name=n, kind="recording", source_id=s)
            for ns in namespaces
            for n, s in SIDS.items()
        ]

    async def read_controls_across(org: str, keys: Any) -> dict[Any, dict[str, Any]]:
        state["sent"].append("controls")
        return {
            (ns, n): {
                "source_id": SIDS[n],
                "retention_days": state["retention"][n],
                "retention_scope": "",
                "follow_store": 0,
                "recording_links": 0,
                "optout_reaction": "",
                "secret_policy": "",
                "secret_allow_patterns": [],
                "version": 1,
            }
            for ns, n in keys
        }

    async def read_states_across(org: str, keys: Any) -> dict[Any, StoredState]:
        state["sent"].append("states")
        return {
            (ns, n): StoredState(SIDS[n], {"counts": {"retention_pending": state["pending"][n]}})
            for ns, n in keys
            if n in state["pending"]
        }

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(sources_store, "active_sources_in", active_sources_in)
    monkeypatch.setattr(store_controls, "read_controls_across", read_controls_across)
    monkeypatch.setattr(gov_store, "read_states_across", read_states_across)

    async def deferred_rule_removals(org: str, namespaces: Any) -> dict[str, Any]:
        state["sent"].append("deferred")
        return {ns: state["rule_deferred"][ns] for ns in namespaces if ns in state["rule_deferred"]}

    monkeypatch.setattr(gov_store, "deferred_rule_removals", deferred_rule_removals)

    async def active_rule_ids(org: str, keys: Any) -> set[tuple[str, str, str, str]]:
        state["sent"].append("rules")
        return {r for r in state["rules"] if r[:2] in set(keys)}

    monkeypatch.setattr(store_rules, "active_rule_ids", active_rule_ids)
    monkeypatch.setattr(source_governance, "utc_now", lambda: NOW)
    return state


def _count(targets: list[tuple[str, str]]) -> int:
    found = asyncio.run(source_governance.hold_conflicts(ORG, {(NS, "H-1"): targets}))
    return found[(NS, "H-1")].past_retention


def test_a_source_target_counts_its_pending_documents(reads: dict[str, Any]) -> None:
    assert _count([("source", "calls")]) == 214


def test_a_document_target_counts_when_past_its_sources_retention(reads: dict[str, Any]) -> None:
    reads["heads"] = {"zoom://old": _head(31), "zoom://young": _head(29)}
    assert _count([("document", "zoom://old")]) == 1
    assert _count([("document", "zoom://young")]) == 0


def test_a_document_of_a_source_without_retention_counts_nothing(reads: dict[str, Any]) -> None:
    reads["heads"] = {"drive://old": _head(400, "drive")}
    assert _count([("document", "drive://old")]) == 0


def test_a_document_under_the_same_holds_source_target_is_counted_once(
    reads: dict[str, Any],
) -> None:
    reads["heads"] = {"zoom://old": _head(31)}
    assert _count([("source", "calls"), ("document", "zoom://old")]) == 214


def test_each_hold_is_counted_over_its_own_targets(reads: dict[str, Any]) -> None:
    reads["heads"] = {"zoom://old": _head(31)}
    found = asyncio.run(
        source_governance.hold_conflicts(
            ORG, {(NS, "H-1"): [("source", "calls")], (NS, "H-2"): [("document", "zoom://old")]}
        )
    )
    assert found == {
        (NS, "H-1"): HoldConflicts(past_retention=214),
        (NS, "H-2"): HoldConflicts(past_retention=1),
    }


def test_an_org_wide_page_counts_every_namespace_in_four_reads(reads: dict[str, Any]) -> None:
    """Fails when a page of holds over many namespaces reads a namespace at a time: a
    list of 200 holds would send hundreds of statements in turn."""
    targets = {(f"ns-{i:03}", f"H-{i}"): [("source", "calls")] for i in range(200)}
    found = asyncio.run(source_governance.hold_conflicts(ORG, targets))
    assert reads["sent"] == ["deferred", "sources", "controls", "states"]
    assert all(c == HoldConflicts(past_retention=214) for c in found.values()) and len(found) == 200
    # A document target adds its namespace's head read, and only that.
    reads["sent"].clear()
    reads["heads"] = {"zoom://old": _head(31)}
    targets[("ns-007", "H-7")] = [("document", "zoom://old")]
    found = asyncio.run(source_governance.hold_conflicts(ORG, targets))
    assert reads["sent"] == ["deferred", "heads", "sources", "controls", "states"]
    assert found[("ns-007", "H-7")] == HoldConflicts(past_retention=1)


def test_rule_matched_counts_the_rule_removals_deferred_under_a_holds_targets(
    reads: dict[str, Any],
) -> None:
    """A rule removal deferred on a hold is what the hold keeps that a rule would delete:
    counted by source target and by document target, each record once."""
    reads["rule_deferred"] = {
        NS: [DeferredRule("zoom://a", "calls", "r_1"), DeferredRule("zoom://b", "calls", "r_1")]
    }
    reads["rules"] = {(NS, "calls", SIDS["calls"], "r_1")}
    found = asyncio.run(
        source_governance.hold_conflicts(
            ORG,
            {
                (NS, "H-1"): [("source", "calls")],
                (NS, "H-2"): [("document", "zoom://a")],
                (NS, "H-3"): [("source", "calls"), ("document", "zoom://a")],
                (NS, "H-4"): [("source", "drive")],
            },
        )
    )
    assert [found[(NS, h)].rule_matched for h in ("H-1", "H-2", "H-3", "H-4")] == [2, 1, 2, 0]
    assert found[(NS, "H-1")].past_retention == 214
    assert reads["sent"].count("rules") == 1


def test_rule_matched_leaves_out_a_record_whose_rule_is_no_longer_active(
    reads: dict[str, Any],
) -> None:
    """Fails when the warning counts a document the release keeps: its rule was removed
    (its deferred record stays until the hold is released), or the rule row is an earlier
    source's of the same name."""
    reads["rule_deferred"] = {
        NS: [
            DeferredRule("zoom://kept", "calls", "r_1"),
            DeferredRule("zoom://let-in", "calls", "r_2"),
            DeferredRule("drive://old", "drive", "r_1"),
        ]
    }
    reads["rules"] = {(NS, "calls", SIDS["calls"], "r_1"), (NS, "drive", "an-earlier-id", "r_1")}
    found = asyncio.run(
        source_governance.hold_conflicts(
            ORG, {(NS, "H-1"): [("document", "zoom://kept"), ("document", "zoom://let-in")]}
        )
    )
    assert found[(NS, "H-1")].rule_matched == 1
    found = asyncio.run(source_governance.hold_conflicts(ORG, {(NS, "H-2"): [("source", "drive")]}))
    assert found[(NS, "H-2")].rule_matched == 0


# ---- through the place handler ----


@pytest.fixture
def placing(monkeypatch: pytest.MonkeyPatch, world: HoldsWorld) -> list[dict[str, Any]]:
    """A build that places holds on a ready fleet, with hold_conflicts recorded."""

    async def ready() -> bool:
        return True

    monkeypatch.setattr(legal_holds, "place_ready", ready)
    world.source("calls")
    world.doc("docs://contract.pdf", "calls", title="Acme MSA")
    calls: list[dict[str, Any]] = []

    async def hold_conflicts(org: str, targets: Any) -> dict[Any, HoldConflicts]:
        calls.append(dict(targets))
        return {key: HoldConflicts(past_retention=1) for key in targets}

    monkeypatch.setattr(source_governance, "hold_conflicts", hold_conflicts)
    return calls


def _place(dry_run: bool) -> Any:
    body = KnowledgeLegalHoldPlaceInput(
        org=ORG,
        namespace=NS,
        reason="Matter 14",
        targets=[HoldTargetInput(kind="document", value="docs://contract.pdf")],
        dry_run=dry_run,
    )
    return asyncio.run(legal_holds.handle_knowledge_legal_hold_place(body))


def test_a_place_dry_run_counts_under_the_empty_key(placing: list[dict[str, Any]]) -> None:
    out = _place(dry_run=True)
    assert out.hold.conflicts == HoldConflicts(past_retention=1)
    assert list(placing[0]) == [(NS, "")]
    assert placing[0][(NS, "")] == [("document", "docs://contract.pdf")]


def test_a_placed_hold_counts_under_its_label(placing: list[dict[str, Any]]) -> None:
    out = _place(dry_run=False)
    assert out.placed
    assert list(placing[-1]) == [(NS, out.hold.hold_id)]


def test_a_failed_count_leaves_conflicts_null_and_the_hold_placed(
    placing: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def down(org: str, targets: Any) -> dict[Any, HoldConflicts]:
        raise RuntimeError("down")

    monkeypatch.setattr(source_governance, "hold_conflicts", down)
    with degradations.scoped() as notes, caplog.at_level(logging.WARNING):
        out = _place(dry_run=False)
    assert out.placed and out.hold.conflicts is None
    assert sum("conflicts not counted" in r.getMessage() for r in caplog.records) == 1
    assert notes == ["knowledge: hold_conflicts_unread (RuntimeError)"]


# ---- import direction ----


def _module_imports(rel: str) -> set[str]:
    names: set[str] = set()
    for node in ast.parse((ROOT / rel).read_text()).body:
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names |= {f"{node.module}.{a.name}" for a in node.names} | {node.module}
    return names


def test_legal_holds_loads_governance_only_inside_its_handlers() -> None:
    assert not any(
        "source_governance" in n for n in _module_imports("server/knowledge/app/legal_holds.py")
    )
    assert "server.knowledge.app.legal_holds" in _module_imports(
        "server/knowledge/app/source_governance.py"
    )
