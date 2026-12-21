"""Accepting a correction plan against the server's stores. Who may accept, the hash, a
stale plan, a refused item, the published row and its redaction go through the server
with tokens of distinct people, for a memory item, a definition item and a procedure
item. The failure cases run the handlers in process with the caller set through the
auth seam: an accept killed between an item's write and its outcome, between a
definition's write and its promotion and after it, two reviewers at once, a cancel
racing an accept, a claim that expires between two items, the erasure of the filer and
of the accepter, and the largest plan. The reports a plan resolves follow: each resolved
on the revision its item published, held open with a reason, or settled by a dismissal,
with a resolve that fails once and an accept killed before it stored the lines."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.ch import get_client  # noqa: E402
from server.core.datetimes import naive_utc_now  # noqa: E402
from server.core.errors import (  # noqa: E402
    ErasureRunningError,
    OverloadedError,
    PreconditionFailedError,
)
from server.core.hashing import served_content_sha256  # noqa: E402
from server.knowledge.api.models_corrections import (  # noqa: E402
    KnowledgeCorrectionsApplyInput,
    KnowledgeCorrectionsCancelInput,
    KnowledgeCorrectionsCloseInput,
)
from server.knowledge.api.models_reports import (  # noqa: E402
    KnowledgeReportsSubmitInput,
    KnowledgeReportsUpdateInput,
)
from server.knowledge.app import citations as citations_app  # noqa: E402
from server.knowledge.app import corrections as corrections_app  # noqa: E402
from server.knowledge.app import corrections_apply  # noqa: E402
from server.knowledge.store import corrections as corrections_store  # noqa: E402
from server.knowledge.store import reports as reports_store  # noqa: E402
from server.memory.api.models_crud import MemoryGetInput, MemorySetInput  # noqa: E402
from server.memory.api.models_lifecycle import MemoryProvenanceInput  # noqa: E402
from server.memory.api.models_procedure import (  # noqa: E402
    ProcedureAddInput,
    ProcedureEvolveInput,
    ProcedureReviseInput,
)
from server.memory.app import procedure_evolve, procedure_ledger  # noqa: E402
from server.memory.app import promote as memory_promote  # noqa: E402
from server.memory.app import write as memory_write  # noqa: E402
from server.memory.app.evidence_reads import handle_memory_provenance  # noqa: E402
from server.memory.app.handlers import handle_memory_get  # noqa: E402
from server.memory.app.procedure import handle_procedure_add  # noqa: E402
from server.memory.domain.procedure_graph import ProcedureGraph, graph_digest  # noqa: E402
from server.operations.base import Role  # noqa: E402
from tests.integration import _corrections  # noqa: E402
from tests.integration import test_corrections as corrections_tests  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_corrections import (  # noqa: E402, F401
    HANDBOOK,
    NS,
    WORDS,
    _again,
    _as,
    _cite,
    _fact,
    _fact_and_report,
    _handbook,
    _on_a_fact,
    _open,
    _opened,
    _plan_body,
    _refused,
    _revise,
    _run_ref,
    _stored,
    _submit,
)
from tests.integration.test_knowledge_reports_reads import _Team  # noqa: E402

pytestmark = pytest.mark.usefixtures("ch_target_required")

# The fixtures of the record's own tests: a connected client, a team and a passed fleet gate.
_ch_connected = corrections_tests._ch_connected
team = corrections_tests.team
rolled_out = corrections_tests.rolled_out

APPLY = "knowledge.corrections.apply"
GET = "knowledge.corrections.get"


def _add(key: str, name: str = "refund", **more: Any) -> dict[str, Any]:
    target = {"memory_key": key, "agent": "cli"}
    item = {"item": name, "action": "add", "target": target}
    return {**item, "value": "Refunds are issued within thirty days.", **more}


async def _awaiting(
    team: _Team, author: str, plan: list[dict[str, Any]], inputs: list[str]
) -> tuple[str, str]:
    """(the id, the plan's hash) of a correction `author` closed with `plan`."""
    cid = await _opened(team, author, inputs)
    got = await _submit(team, author, cid, plan)
    assert got.status_code == 200, got.text
    return cid, str(got.json()["correction"]["plan_sha256"])


async def _one_item(team: _Team, author: str) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    """A plan of one `revise` that cites the handbook: its id, hash, fact and document."""
    fact = await _fact(team, author)
    document = await _handbook(team, author)
    cid, sha = await _awaiting(
        team, author, [_revise(fact, citations=[_cite(document)])], [f"memory:{fact['memory_id']}"]
    )
    return cid, sha, fact, document


async def _accept(team: _Team, token: str, cid: str, sha: str) -> Any:
    return await _again(team, token, APPLY, correction_id=cid, approved_sha256=sha)


async def _read(team: _Team, token: str, cid: str) -> dict[str, Any]:
    return dict((await team.call(token, GET, correction_id=cid))["correction"])


async def _row(org: str, namespace: str, key: str) -> dict[str, Any]:
    """The stored head of one memory key, unprojected: the test's own read."""
    rows = await get_client().query_all(
        "SELECT * FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        " AND memory_key = {key:String} SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": namespace, "key": key},
    )
    assert len(rows) == 1, rows
    return dict(rows[0])


async def test_the_author_and_a_service_account_cannot_accept(team: _Team) -> None:
    """Fails when the plan's author or a service account publishes, or is refused with
    another reason than `actor` and `service_account`."""
    ann = team.token("ann", "writer")
    cid, sha, fact, _ = await _one_item(team, ann)
    robot = str(
        team.mint(
            org=team.org,
            namespaces=[team.ns],
            roles=["admin"],
            subject=f"sa:{team.name('robot')}",
            is_service_account=True,
        )
    )
    for token, reason in ((team.token("ann", "admin"), "actor"), (robot, "service_account")):
        refused = await _accept(team, token, cid, sha)
        assert _refused(refused) == (403, "AUTH_INSUFFICIENT", reason), refused.text
    # A writer is no admin: the gate refuses before the handler.
    assert (await _accept(team, ann, cid, sha)).status_code == 403
    seen = await _read(team, team.token("ann", "admin"), cid)
    assert (seen["actions"], seen["action_reasons"]) == (["cancel"], {"apply": "actor"})
    assert (await _read(team, robot, cid))["action_reasons"] == {"apply": "service_account"}
    bob = await _read(team, team.token("bob", "admin"), cid)
    assert (bob["actions"], bob["action_reasons"]) == (["cancel", "apply"], {})
    # A sentinel write lands; the fact and the plan are as they were.
    await _fact(team, ann, key="pricing/sentinel", value="Seats are billed yearly.")
    head = (await _corrections.heads(team.org, team.ns))[cid]
    assert (head["version"], head["plan_state"], head["outcomes"]) == (2, "awaiting_review", "[]")
    now = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert now["version_text"] == fact["version_text"]


async def test_the_filer_cannot_accept_a_plan_that_rests_only_on_their_report(team: _Team) -> None:
    """Fails when the filer of the only report an item rests on accepts it, or is refused
    on a plan whose item holds a citation that was found."""
    ann, ben = team.token("ann", "admin"), team.token("ben", "admin")
    fact = await _fact(team, ann)
    other = await _fact(team, ann, key="pricing/seat", value="A seat is $3 a month.")
    document = await _handbook(team, ann)
    filed = await team.call(
        ben,
        "knowledge.reports.submit",
        agent="cli",
        kind="incorrect",
        target_kind="memory",
        target_key="pricing/plan",
        problem="The price is wrong.",
    )
    report = f"report:{filed['report_id']}"
    cid, sha = await _awaiting(
        team, ann, [_revise(fact, supports=[report])], [f"memory:{fact['memory_id']}"]
    )
    refused = await _accept(team, ben, cid, sha)
    assert _refused(refused) == (403, "AUTH_INSUFFICIENT", "filer"), refused.text
    assert (await _read(team, ben, cid))["action_reasons"] == {"apply": "filer"}
    cited, cited_sha = await _awaiting(
        team,
        ann,
        [
            _revise(
                other,
                value="A seat is $4 a month.",
                supports=[report],
                citations=[_cite(document)],
            )
        ],
        [f"memory:{other['memory_id']}"],
    )
    accepted = await _accept(team, ben, cited, cited_sha)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["correction"]["plan_state"] == "applied"
    # Someone else accepts the plan the filer could not.
    cat = await _accept(team, team.token("cat", "admin"), cid, sha)
    assert cat.status_code == 200 and cat.json()["correction"]["plan_state"] == "applied"


async def test_a_wrong_hash_is_refused_with_the_current_one(team: _Team) -> None:
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, fact, _ = await _one_item(team, ann)
    refused = await _accept(team, bob, cid, "0" * 64)
    assert _refused(refused) == (409, "PRECONDITION_FAILED", "plan_sha256"), refused.text
    assert refused.json()["detail"]["current_sha256"] == sha
    missing = await _accept(team, bob, cid[:-2] + "09", sha)
    assert missing.status_code == 404, missing.text
    assert (await _corrections.heads(team.org, team.ns))[cid]["version"] == 2
    now = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert now["version_text"] == fact["version_text"]


async def test_an_edited_source_makes_the_plan_stale_and_writes_nothing(team: _Team) -> None:
    """Fails when a memory row changed, the plan is not `stale`, or a later accept is
    not refused with that state."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, fact, document = await _one_item(team, ann)
    await _handbook(team, ann, text=HANDBOOK.replace("twelve", "fourteen"))
    refused = await _accept(team, bob, cid, sha)
    assert _refused(refused) == (409, "PRECONDITION_FAILED", "stale"), refused.text
    detail = refused.json()["detail"]
    assert (detail["plan_state"], detail["items"]) == (
        "stale",
        [{"item": "price", "reason": "superseded"}],
    )
    seen = await _read(team, bob, cid)
    assert (seen["plan_state"], seen["applied_items"], seen["decided_by"]) == (
        "stale",
        0,
        team.name("bob"),
    )
    (outcome,) = seen["outcomes"]
    assert (outcome["item"], outcome["state"], outcome["reason"]) == (
        "price",
        "stale",
        "superseded",
    )
    assert seen["action_reasons"] == {"cancel": "state", "apply": "state"}
    now = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert (now["version_text"], now["value"]) == (fact["version_text"], fact["value"])
    again = await _accept(team, bob, cid, sha)
    assert _refused(again) == (409, "PRECONDITION_FAILED", "state"), again.text
    assert again.json()["detail"]["plan_state"] == "stale"
    assert (await _corrections.heads(team.org, team.ns))[cid]["version"] == 3


async def test_a_moved_target_makes_the_plan_stale(team: _Team) -> None:
    """Fails when a plan whose row was written again, or whose free key was taken, is
    published, or names another reason than `target_changed` and `key_holds_row`."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    cited = [_cite(document)]
    plan = [_revise(fact, citations=cited), _add("pricing/refund", citations=cited)]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    moved = await _fact(team, ann, value="The plan is $11 a month.")
    taken = await _fact(team, ann, key="pricing/refund", value="No refunds.")
    refused = await _accept(team, bob, cid, sha)
    assert _refused(refused) == (409, "PRECONDITION_FAILED", "stale"), refused.text
    assert refused.json()["detail"]["items"] == [
        {"item": "price", "reason": "target_changed"},
        {"item": "refund", "reason": "key_holds_row"},
    ]
    for key, held in (("pricing/plan", moved), ("pricing/refund", taken)):
        now = await team.call(ann, "memory.get", agent="cli", memory_key=key)
        assert now["version_text"] == held["version_text"]
    assert (await _read(team, bob, cid))["plan_state"] == "stale"


async def test_a_reviewer_without_source_access_is_refused_and_the_plan_stays_open(
    team: _Team,
) -> None:
    """Fails when the refusal names the document, the plan's state changed, or a
    reviewer who reads the document cannot accept afterwards."""
    other = f"elsewhere-{team.tag}"

    def wide(who: str, role: str) -> str:
        return str(
            team.mint(
                org=team.org,
                namespaces=[team.ns, other],
                roles=[role],
                subject=team.name(who),
                is_service_account=False,
            )
        )

    ann = wide("ann", "writer")
    fact = await _fact(team, ann, user_id="u1")
    document = await _handbook(team, ann, uri="docs/elsewhere-only.md", namespace=other)
    plan = [_revise(fact, citations=[_cite(document, namespace=other)])]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    refused = await _accept(team, team.token("bob", "admin"), cid, sha)
    assert _refused(refused) == (403, "AUTH_INSUFFICIENT", "citation_unreadable"), refused.text
    assert refused.json()["detail"]["item"] == "price"
    assert not any(part in refused.text for part in (document["uri"], other, "clause0"))
    head = (await _corrections.heads(team.org, team.ns))[cid]
    assert (head["version"], head["plan_state"], head["outcomes"]) == (2, "awaiting_review", "[]")
    accepted = await _accept(team, wide("cat", "admin"), cid, sha)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["correction"]["plan_state"] == "applied"


async def test_a_second_accept_answers_applied_with_the_first_accepts_revision(team: _Team) -> None:
    """Fails when an item's `memory_id` or `version` differs between the two answers,
    the plan is not `applied`, or the second accept wrote a row."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, fact, _ = await _one_item(team, ann)
    first = await _accept(team, bob, cid, sha)
    assert first.status_code == 200, first.text
    answer = first.json()
    (outcome,) = answer["outcomes"]
    assert answer["correction"]["outcomes"] == answer["outcomes"]
    assert (answer["correction"]["plan_state"], answer["correction"]["applied_items"]) == (
        "applied",
        1,
    )
    assert (outcome["item"], outcome["state"], outcome["memory_id"]) == (
        "price",
        "applied",
        fact["memory_id"],
    )
    published = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert (published["version_text"], published["content_sha256"], published["value"]) == (
        outcome["version_text"],
        outcome["content_sha256"],
        "The plan is $12 a month.",
    )
    second = await _accept(team, team.token("cat", "admin"), cid, sha)
    assert _refused(second) == (409, "PRECONDITION_FAILED", "state"), second.text
    detail = second.json()["detail"]
    assert (detail["plan_state"], detail["outcomes"]) == ("applied", [outcome])
    after = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert after["version_text"] == published["version_text"]
    assert (await _corrections.heads(team.org, team.ns))[cid]["version"] == 3


@pytest.mark.parametrize("plan_state", ["rejected", "stale", "applied", ""])
async def test_accept_on_a_rejected_stale_or_applied_plan_writes_nothing(
    team: _Team, plan_state: str
) -> None:
    """Fails when a plan that takes no decision, or a correction with no plan, is
    accepted or written to."""
    bob = team.token("bob", "admin")
    row = _stored(team.org, team.ns, 7, opened_by=f"human:{team.name('ann')}")
    row |= {"state": "closed", "result": "awaiting_review", "plan_state": plan_state}
    if not plan_state:
        row |= {"result": "no_correction_needed"}
    await _corrections.insert(row)
    refused = await _accept(team, bob, row["correction_id"], "a" * 64)
    assert _refused(refused) == (409, "PRECONDITION_FAILED", "state"), refused.text
    detail = refused.json()["detail"]
    assert (detail["state"], detail.get("plan_state", "")) == ("closed", plan_state)
    # A sentinel write lands; the correction holds the one version it had.
    await _fact(team, bob, key="pricing/sentinel", value="Seats are billed yearly.")
    assert [v["version"] for v in await _corrections.stored(team.org, team.ns)] == [1]


async def test_the_published_row_names_the_correction_the_citation_and_the_reviewer(
    team: _Team,
) -> None:
    """Fails when `memory.provenance` lacks the trace, the cited document or the
    reviewer's actor, the class is not `derived`, or the row's grade is not `cited`."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    cited = [_cite(document)]
    plan = [_revise(fact, citations=cited), _add("pricing/refund", citations=cited)]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    for key, name in (("pricing/plan", "price"), ("pricing/refund", "refund")):
        served = await team.call(bob, "memory.provenance", agent="cli", memory_key=key)
        assert (
            served["source_trace"],
            served["actor"],
            served["source_class"],
            served["source_resource_id"],
        ) == (f"correction:{cid}:{name}", f"human:{team.name('bob')}", "derived", document["uri"])
        row = await _row(team.org, team.ns, key)
        assert (row["agent"], row["user_id"], row["session_id"]) == ("cli", "-", "-")
        assert row["grounding"] == "cited"
        (kept,) = json.loads(row["evidence"])["citations"]
        assert (kept["key"], kept["version"]) == (document["uri"], document["revision"])
        assert "twelve" not in row["evidence"]


async def test_a_revise_item_keeps_the_rows_pin_tags_and_validity(team: _Team) -> None:
    """Fails when the published version lost the row's pin, tags or validity bounds."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    document = await _handbook(team, ann)
    key = {"agent": "cli", "memory_key": "pricing/pinned"}
    start = naive_utc_now().replace(microsecond=0)
    bounds = {
        "valid_at": start.isoformat(),
        "valid_to": (start + timedelta(days=365)).isoformat(),
    }
    await team.call(
        ann, "memory.pin", **key, value="The plan is $10 a month.", tags=["price"], **bounds
    )
    fact = await team.call(ann, "memory.get", **key)
    assert fact["pinned"] is True and fact["tags"] == ["price"]
    cid, sha = await _awaiting(
        team, ann, [_revise(fact, citations=[_cite(document)])], [f"memory:{fact['memory_id']}"]
    )
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["correction"]["plan_state"] == "applied", accepted.text
    now = await team.call(ann, "memory.get", **key)
    assert (now["value"], now["pinned"], now["tags"]) == (
        "The plan is $12 a month.",
        True,
        ["price"],
    )
    assert (now["valid_at"], now["valid_to"]) == (fact["valid_at"], fact["valid_to"])
    assert now["memory_id"] == fact["memory_id"]


async def test_a_later_search_serves_the_corrected_revision(team: _Team) -> None:
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, _, _ = await _one_item(team, ann)
    assert (await _accept(team, bob, cid, sha)).status_code == 200
    deadline = time.monotonic() + 30
    while True:
        found = await team.call(ann, "memory.search", agent="cli", query="what the plan costs")
        values = [
            hit["content_excerpt"]
            for hit in found["results"]
            if hit["memory_key"] == "pricing/plan"
        ]
        if values or time.monotonic() > deadline:
            break
        await asyncio.sleep(0.5)
    assert len(values) == 1 and "The plan is $12 a month." in values[0], found
    assert "$10" not in json.dumps(found)


async def test_a_refused_item_is_recorded_and_the_rest_are_published(team: _Team) -> None:
    """Fails when the plan is not `partly_applied` with the refusal's code, the outcome
    stores the pattern's reason, a published item is written twice, or a repeat after
    the pattern is removed leaves the item."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    document = await _handbook(team, ann)
    cited = [_cite(document)]
    plan = [
        _add("pricing/a", "a", value="Annual plans are billed in January.", citations=cited),
        _add("pricing/b", "b", value="The mark is zq-banned-phrase here.", citations=cited),
        _add("pricing/c", "c", value="Students get a discount of ten percent.", citations=cited),
    ]
    fact = await _fact(team, ann)
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    banned = await team.call(
        bob,
        "blacklist.add",
        pattern="zq-banned-phrase",
        pattern_type="substring",
        scope="namespace",
        reason="consent",
        created_by="bob",
    )
    first = await _accept(team, bob, cid, sha)
    assert first.status_code == 200, first.text
    answer = first.json()
    assert (answer["correction"]["plan_state"], answer["correction"]["applied_items"]) == (
        "partly_applied",
        2,
    )
    states = {o["item"]: (o["state"], o["code"]) for o in answer["outcomes"]}
    assert states == {"a": ("applied", ""), "b": ("refused", "BLACKLISTED"), "c": ("applied", "")}
    # The pattern's reason is its author's text: the outcome holds the code alone.
    assert [o["reason"] for o in answer["outcomes"]] == ["", "", ""]
    assert "consent" not in json.dumps(
        (await _corrections.heads(team.org, team.ns))[cid], default=str
    )
    assert answer["correction"]["actions"] == ["cancel", "apply"]
    gone = await team.send(ann, "memory.get", agent="cli", memory_key="pricing/b")
    assert gone.json()["found"] is False
    await team.call(bob, "blacklist.remove", pattern_id=banned["pattern_id"])
    second = await _accept(team, bob, cid, sha)
    assert second.status_code == 200, second.text
    again = second.json()
    assert again["correction"]["plan_state"] == "applied"
    by_item = {o["item"]: o for o in again["outcomes"]}
    assert [o["item"] for o in again["outcomes"]] == ["a", "b", "c"]
    assert by_item["b"]["state"] == "applied"
    for name in ("a", "c"):
        before = next(o for o in answer["outcomes"] if o["item"] == name)
        assert by_item[name] == before


async def test_a_callers_write_with_the_correction_trace_is_refused(team: _Team) -> None:
    ann = team.token("ann", "writer")
    trace = "correction:cor-0123456789abcdef0123-01:price"
    one = await team.send(
        ann, "memory.set", agent="cli", memory_key="pricing/x", value="x", source_trace=trace
    )
    many = await team.send(
        ann,
        "memory.bulk_set",
        agent="cli",
        items=[{"memory_key": "pricing/y", "value": "y", "source_trace": trace}],
    )
    assert (one.status_code, many.status_code) == (422, 422), (one.text, many.text)
    for key in ("pricing/x", "pricing/y"):
        got = await team.send(ann, "memory.get", agent="cli", memory_key=key)
        assert got.json()["found"] is False


async def test_redacting_the_published_version_blanks_the_plan_item(team: _Team) -> None:
    """Fails when `get` still serves the item's value, a stage reason, the closing
    reason or the hash changed after the published version was redacted."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    cid = await _opened(team, ann, [f"memory:{fact['memory_id']}"])
    stage = {"correction_id": cid, "stage": "read", "outcome": "skipped", "reason": "It says $12."}
    assert (await _again(team, ann, "knowledge.corrections.checkpoint", **stage)).status_code == 200
    got = await _submit(team, ann, cid, [_revise(fact, citations=[_cite(document)])])
    sha = got.json()["correction"]["plan_sha256"]
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    (outcome,) = accepted.json()["outcomes"]
    await _fact(team, ann, value="The plan is $15 a month.")
    scrubbed = await team.call(
        bob,
        "memory.redact",
        memory_id=outcome["memory_id"],
        version=outcome["version_text"],
        reason="wrong text",
    )
    assert scrubbed["redacted"] is True
    seen = await _read(team, bob, cid)
    (item,) = seen["plan"]
    assert (item["proposed"], item["redacted"]) == (None, True)
    assert (seen["reason"], [s["reason"] for s in seen["stages"]]) == ("", [""])
    assert (seen["plan_sha256"], seen["plan_state"]) == (sha, "applied")
    assert "$12" not in json.dumps((await _corrections.heads(team.org, team.ns))[cid], default=str)


async def test_redacting_a_version_the_published_one_copies_blanks_the_plan_item(
    team: _Team,
) -> None:
    """Fails when a redaction that scrubs the published version as a later copy of the
    version it names leaves the item's value in the correction. The plan adds a text at
    a key whose expired row held the same text, so the published version follows it
    under the same id."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    document = await _handbook(team, ann)
    fact = await _fact(team, ann)
    key = {"agent": "cli", "memory_key": "pricing/refund"}
    text = "Refunds are issued within thirty days."
    expired = await team.call(ann, "memory.set", **key, value=text, ttl_seconds=1)
    for _ in range(40):
        if not (await team.call(ann, "memory.get", **key))["found"]:
            break
        await asyncio.sleep(0.25)
    plan = [_add("pricing/refund", value=text, citations=[_cite(document)])]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    (outcome,) = accepted.json()["outcomes"]
    assert (outcome["state"], outcome["memory_id"]) == ("applied", expired["memory_id"])
    await team.call(ann, "memory.set", **key, value="Refunds take sixty days.")
    scrubbed = await team.call(
        bob,
        "memory.redact",
        memory_id=expired["memory_id"],
        version=str(expired["version"]),
        reason="wrong text",
    )
    assert scrubbed["redacted"] is True
    (item,) = (await _read(team, bob, cid))["plan"]
    assert (item["proposed"], item["redacted"]) == (None, True)
    assert "thirty days" not in (await _corrections.heads(team.org, team.ns))[cid]["plan"]


async def test_accept_is_not_served_over_mcp(team: _Team) -> None:
    """Fails when the tool list carries the op or a call by name reaches it."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, _, _ = await _one_item(team, ann)
    headers = {"Authorization": f"Bearer {bob}", "Accept": "application/json"}
    listed = await team.http.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
    )
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert not any("corrections_apply" in name for name in names)
    body = {"org": team.org, "namespace": team.ns, "correction_id": cid, "approved_sha256": sha}
    for name, arguments in (
        ("loom_op", {"op": APPLY, "arguments": body}),
        ("loom_knowledge_corrections_apply", body),
    ):
        call = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        answer = (await team.http.post("/mcp", json=call, headers=headers)).json()
        refused = answer.get("result") or {}
        assert refused.get("isError") is True or "error" in answer, answer
        if name == "loom_op":
            assert refused["structuredContent"]["code"] == "OP_NOT_ON_MCP", answer
    assert (await _corrections.heads(team.org, team.ns))[cid]["plan_state"] == "awaiting_review"
    # A host's own step stays callable.
    call = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": GET, "arguments": body}},
    }
    read = (await team.http.post("/mcp", json=call, headers=headers)).json()["result"]
    assert read.get("isError") is not True, read


# In process: the caller is set through the auth seam, so one test is two people.


async def _plan_in_process(
    monkeypatch: pytest.MonkeyPatch, org: str, *, add: bool = False
) -> tuple[str, str, Any]:
    """A plan alice submitted, in process: its id, its hash and the fact it is about.
    The plan revises the fact, and with `add` then adds a row, each resting on a report."""
    _as(monkeypatch, org, "alice", Role.WRITER)
    memory, report = await _fact_and_report(org)
    cid = (await _open(org, [f"memory:{memory.memory_id}"])).correction.correction_id
    body = _plan_body(org, cid, memory, supports=[f"report:{report}"])
    if add:
        extra = {
            "item": "refund",
            "action": "add",
            "target": {"memory_key": "pricing/refund", "agent": "cli"},
            "value": "Refunds are issued within thirty days.",
            "supports": [f"report:{report}"],
        }
        body = KnowledgeCorrectionsCloseInput(
            **body.model_dump(exclude={"plan"}),
            plan=[*(i.model_dump() for i in body.plan or []), extra],
        )
    closed = await corrections_app.handle_knowledge_corrections_close(body)
    return cid, closed.correction.plan_sha256, memory


async def _apply(org: str, cid: str, sha: str) -> Any:
    return await corrections_apply.handle_knowledge_corrections_apply(
        KnowledgeCorrectionsApplyInput(
            org=org, namespace=NS, correction_id=cid, approved_sha256=sha
        )
    )


async def _history(org: str, key: str, namespace: str = NS) -> list[dict[str, Any]]:
    """Every stored version of one memory key that an accept published, as ClickHouse
    holds it: under Postgres that copy lags the commit."""
    rows = await get_client().query_all(
        "SELECT version, source_trace, toString(content_sha256) AS content_sha256"
        " FROM loom.memory_versions"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
        " AND startsWith(source_trace, 'correction:') ORDER BY version"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": namespace, "key": key},
    )
    return [dict(r) for r in rows]


@pytest.mark.usefixtures("rolled_out")
@pytest.mark.parametrize("killed", ["price", "refund"])
async def test_an_accept_killed_between_an_items_write_and_its_outcome_resumes_without_a_second_write(
    monkeypatch: pytest.MonkeyPatch, killed: str
) -> None:
    """Fails when the retry of an accept whose outcome write failed after a `revise`
    or an `add` item's write goes `stale`, writes the item a second time, or leaves the
    other item unpublished."""
    org = unique_org("corrk")
    cid, sha, _ = await _plan_in_process(monkeypatch, org, add=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    store = corrections_app.write_version
    failed = []

    async def dies_once(row: dict[str, Any], *args: Any, **kw: Any) -> None:
        # The process stops after the item's memory write and before its outcome is sent.
        last = json.loads(row["outcomes"])[-1]["item"]
        if last == killed and not failed:
            failed.append(last)
            raise ConnectionError("the process was killed")
        await store(row, *args, **kw)

    monkeypatch.setattr(corrections_app, "write_version", dies_once)
    with pytest.raises(ConnectionError):
        await _apply(org, cid, sha)
    assert failed == [killed]
    retried = await _apply(org, cid, sha)
    assert retried.correction.plan_state == "applied"
    assert [(o.item, o.state) for o in retried.outcomes] == [
        ("price", "applied"),
        ("refund", "applied"),
    ]
    for key, name in (("pricing/plan", "price"), ("pricing/refund", "refund")):
        (written,) = await _history(org, key)
        outcome = next(o for o in retried.outcomes if o.item == name)
        assert (written["version"], written["content_sha256"]) == (
            outcome.version,
            outcome.content_sha256,
        )


@pytest.mark.usefixtures("rolled_out")
async def test_two_reviewers_accepting_at_once_publish_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a key holds two versions with the item's trace after two accepts ran
    at once."""
    org = unique_org("corrt")
    cid, sha, _ = await _plan_in_process(monkeypatch, org, add=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    answers = await asyncio.gather(
        *(_apply(org, cid, sha) for _ in range(2)), return_exceptions=True
    )
    done = [a for a in answers if not isinstance(a, Exception)]
    assert done, answers
    for late in (a for a in answers if isinstance(a, Exception)):
        # The second waited for the claim and found the plan applied, or did not get it.
        assert isinstance(late, PreconditionFailedError | OverloadedError), late
    assert done[0].correction.plan_state == "applied"
    for key in ("pricing/plan", "pricing/refund"):
        assert len(await _history(org, key)) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_cancel_racing_accept_leaves_one_final_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the plan ends both rejected and applied, or a rejected plan published
    a row."""
    org = unique_org("corrr")
    cid, sha, _ = await _plan_in_process(monkeypatch, org)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    cancel = corrections_app.handle_knowledge_corrections_cancel(
        KnowledgeCorrectionsCancelInput(org=org, namespace=NS, correction_id=cid, reason=WORDS)
    )
    accepted, cancelled = await asyncio.gather(
        _apply(org, cid, sha), cancel, return_exceptions=True
    )
    head = (await _corrections.heads(org, NS))[cid]
    published = await _history(org, "pricing/plan")
    if head["plan_state"] == "rejected":
        assert isinstance(accepted, PreconditionFailedError | OverloadedError), accepted
        assert not published and head["applied_items"] == 0
    else:
        assert head["plan_state"] == "applied" and len(published) == 1
        assert isinstance(cancelled, PreconditionFailedError | OverloadedError), cancelled


@pytest.mark.usefixtures("rolled_out")
async def test_a_claim_that_expires_between_items_keeps_the_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the first item's outcome is lost, the answer is not 503, or the retry
    does not publish the second item once."""
    org = unique_org("corrx")
    cid, sha, _ = await _plan_in_process(monkeypatch, org, add=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    # A shorter claim, so its share of work runs out while the second write waits.
    monkeypatch.setattr(corrections_apply, "CLAIM_TTL_S", 30.0)
    set_row = memory_write.handle_memory_set
    slow = []

    async def outlasts_the_claim(input: MemorySetInput) -> Any:
        if input.memory_key == "pricing/refund" and not slow:
            slow.append(input.memory_key)
            # Never answers: the claim's own bound cuts the write off.
            await asyncio.Event().wait()
        return await set_row(input)

    monkeypatch.setattr(memory_write, "handle_memory_set", outlasts_the_claim)
    with pytest.raises(OverloadedError) as cut:
        await _apply(org, cid, sha)
    assert cut.value.status_code == 503 and slow == ["pricing/refund"]
    head = (await _corrections.heads(org, NS))[cid]
    assert (head["plan_state"], head["applied_items"]) == ("partly_applied", 1)
    assert [o["item"] for o in json.loads(head["outcomes"])] == ["price"]
    retried = await _apply(org, cid, sha)
    assert retried.correction.plan_state == "applied"
    assert len(await _history(org, "pricing/refund")) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_an_erasure_in_flight_refuses_the_accept_before_any_item_is_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an accept that an erasure reaching the correction refuses has written
    a memory row or an outcome, or does not ask about the people the row names and the
    reviewer."""
    org = unique_org("corre")
    cid, sha, memory = await _plan_in_process(monkeypatch, org, add=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    asked = []

    async def running(org: str, namespace: str, since_s: int, people: set[str] | None) -> bool:
        asked.append(people)
        return True

    monkeypatch.setattr("server.knowledge.app.gaps.erasure_since", running)
    with pytest.raises(ErasureRunningError):
        await _apply(org, cid, sha)
    assert asked == [{"alice", "bob"}]
    # Read where the server serves rows: under Postgres, ClickHouse's copy lags the commit.
    key = {"org": org, "namespace": NS, "agent": "cli"}
    plan = await handle_memory_get(MemoryGetInput(**key, memory_key="pricing/plan"))
    assert (plan.version, plan.value) == (memory.version, memory.value)
    assert not (await handle_memory_get(MemoryGetInput(**key, memory_key="pricing/refund"))).found
    head = (await _corrections.heads(org, NS))[cid]
    assert (head["plan_state"], head["outcomes"]) == ("awaiting_review", "[]")


@pytest.mark.usefixtures("rolled_out")
async def test_the_published_row_outlives_the_corrections_erasure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when erasing the filer a plan rests on removes the published row, leaves
    the correction, or makes `memory.provenance` fail."""
    org = unique_org("corro")
    cid, sha, _ = await _plan_in_process(monkeypatch, org)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    assert (await _apply(org, cid, sha)).correction.plan_state == "applied"
    await _corrections.erase_user(org, ["alice"])
    assert cid not in await _corrections.heads(org, NS)
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": "pricing/plan"}
    row = await handle_memory_get(MemoryGetInput(**key))
    assert (row.found, row.value, row.actor) == (True, "The plan is $12 a month.", "human:bob")
    served = await handle_memory_provenance(MemoryProvenanceInput(**key))
    assert served.source_trace == f"correction:{cid}:price"


@pytest.mark.usefixtures("rolled_out")
async def test_erasing_the_accepter_clears_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the erasure of a person who accepted items of the plan, in its first
    accept or a later one, deletes the correction or leaves their name on it, or when a
    redaction stores the name of the person who made it."""
    org = unique_org("corrn")
    cid, sha, _ = await _plan_in_process(monkeypatch, org, add=True)
    set_row = memory_write.handle_memory_set
    refused = []

    async def refuses_once(input: MemorySetInput) -> Any:
        if input.memory_key == "pricing/refund" and not refused:
            refused.append(input.memory_key)
            raise PreconditionFailedError("the key is held")
        return await set_row(input)

    monkeypatch.setattr(memory_write, "handle_memory_set", refuses_once)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    first = (await _apply(org, cid, sha)).correction
    assert (first.plan_state, first.decided_by) == ("partly_applied", "bob")
    # A second admin accepts the item the first accept left refused.
    _as(monkeypatch, org, "carol", Role.ADMIN)
    second = (await _apply(org, cid, sha)).correction
    assert (second.plan_state, second.decided_by) == ("applied", "carol")
    # A third admin's redaction of the published text names nobody new.
    _as(monkeypatch, org, "erin", Role.ADMIN)
    text = served_content_sha256("The plan is $12 a month.")
    await corrections_app.redact_item(org, NS, cid, "price", text)
    head = (await _corrections.heads(org, NS))[cid]
    assert [i["value"] for i in json.loads(head["plan"]) if i["item"] == "price"] == [None]
    assert "erin" not in json.dumps(head, default=str)
    for person in ("carol", "bob"):
        await _corrections.erase_user(org, [person])
        for _ in range(120):
            if person not in json.dumps(await _corrections.stored(org, NS), default=str):
                break
            await asyncio.sleep(0.25)
    versions = [v for v in await _corrections.stored(org, NS) if v["correction_id"] == cid]
    assert versions and versions[-1]["plan_state"] == "applied"
    assert all(v["decided_by"] == "" for v in versions)
    stored = json.dumps(versions, default=str)
    assert not any(person in stored for person in ("bob", "carol", "erin")), stored


@pytest.mark.usefixtures("rolled_out")
async def test_ten_items_with_fifty_citations_take_one_citation_check_a_call(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accept of 10 items and 50 citations makes more than one citation
    check a call, does not end `applied`, or leaves a key whose versions hold another
    row, text or trace than the one its outcome names, from that outcome's version on.
    An accept cut off at its claim's share is sent again, as its caller does; no
    wall-clock bound is asserted here."""
    ann = team.token("ann", "writer")
    document = await _handbook(team, ann)
    fact = await _fact(team, ann)
    plan = [
        _add(
            f"pricing/wide-{n}",
            f"item-{n}",
            value=f"Tier {n} costs {n + 20} dollars for each seat every month.",
            citations=[_cite(document)] * 5,
        )
        for n in range(10)
    ]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    check = citations_app.check_citations
    checks = []

    async def counted(*args: Any, **kw: Any) -> Any:
        checks.append(len(args[2]))
        return await check(*args, **kw)

    monkeypatch.setattr(citations_app, "check_citations", counted)
    monkeypatch.setattr(
        "server.auth.context.current_auth",
        lambda: _person(team, "bob"),
    )
    body = KnowledgeCorrectionsApplyInput(
        org=team.org, namespace=team.ns, correction_id=cid, approved_sha256=sha
    )
    answer = None
    for _ in range(10):
        try:
            answer = await corrections_apply.handle_knowledge_corrections_apply(body)
            break
        except OverloadedError:
            continue
    assert answer is not None, checks
    assert answer.correction.plan_state == "applied" and answer.correction.applied_items == 10
    assert checks and all(n == 50 for n in checks), checks
    outcomes = {o.item: o for o in answer.outcomes}
    for n in range(10):
        # The items are near twins: a later item's write marks an earlier row as
        # conflicting, which stores a further version of the same row and text.
        rows = await get_client().query_all(
            "SELECT version, source_trace, toString(memory_id) AS memory_id,"
            " toString(content_sha256) AS content_sha256 FROM loom.memory_versions"
            " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
            " ORDER BY version SETTINGS select_sequential_consistency = 1",
            params={"org": team.org, "ns": team.ns, "key": f"pricing/wide-{n}"},
        )
        outcome = outcomes[f"item-{n}"]
        written = {(r["source_trace"], r["memory_id"], r["content_sha256"]) for r in rows}
        assert written == {
            (f"correction:{cid}:item-{n}", outcome.memory_id, outcome.content_sha256)
        }, rows
        assert rows[0]["version"] == outcome.version, rows


def _person(team: _Team, who: str) -> Any:
    from server.auth.jwt import AuthInfo

    return AuthInfo(
        subject=team.name(who),
        org=team.org,
        namespaces=(team.ns,),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )


@pytest.mark.skipif(
    os.environ.get("LOOM_STORAGE_AUTHORITY") != "postgres",
    reason="runs under the Postgres memory authority",
)
async def test_accept_under_the_postgres_authority_publishes_once(team: _Team) -> None:
    """Fails when, with Postgres holding live memory, an accept and its repeat leave the
    key at another revision than the one the first accept answered."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, _, _ = await _one_item(team, ann)
    first = await _accept(team, bob, cid, sha)
    assert first.status_code == 200, first.text
    (outcome,) = first.json()["outcomes"]
    second = await _accept(team, bob, cid, sha)
    assert second.json()["detail"]["outcomes"] == [outcome], second.text
    now = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert (now["version_text"], now["value"]) == (
        outcome["version_text"],
        "The plan is $12 a month.",
    )


# A definition item and a procedure item: each is published through its record's path.

ARR = {"term": "ARR", "aliases": ["annual recurring revenue"], "body": "Revenue a year."}
STEPS = ["Check the order", "Refund the card"]
PROCEDURE = "procedure_refund"


def _graph(*steps: str) -> dict[str, Any]:
    """A linear graph of `steps`, with the ids `procedure.add` gives a step list."""
    nodes = [{"id": f"n{n + 1}", "kind": "step", "text": text} for n, text in enumerate(steps)]
    edges = [{"src": f"n{n + 1}", "dst": f"n{n + 2}"} for n in range(len(steps) - 1)]
    return {"nodes": nodes, "edges": edges}


LONGER = _graph(STEPS[0], "Ask a manager", STEPS[1])


def _digest(graph: dict[str, Any]) -> str:
    return graph_digest(ProcedureGraph.model_validate(graph))


def _definition(key: str = "definition/arr", name: str = "term", **more: Any) -> dict[str, Any]:
    target = {"memory_key": key, "memory_type": "definition"}
    return {"item": name, "action": "add", "target": target, "value": ARR, **more}


def _steps(digest: str, name: str = "steps", **more: Any) -> dict[str, Any]:
    target = {"memory_key": PROCEDURE, "agent": "cli", "graph_digest": digest}
    return {"item": name, "action": "procedure", "target": target, "value": LONGER, **more}


async def _report_on(team: _Team, token: str, key: str = "pricing/plan") -> str:
    """The id of a report `token` filed on the memory row at `key`."""
    filed = await team.call(
        token,
        "knowledge.reports.submit",
        agent="cli",
        kind="incorrect",
        target_kind="memory",
        target_key=key,
        problem="This is wrong.",
    )
    return str(filed["report_id"])


async def _procedure(team: _Team, token: str) -> tuple[dict[str, Any], str]:
    """A procedure `token` added: its row as `memory.get` serves it, and the digest of
    the graph it serves."""
    await team.call(
        token, "procedure.add", agent="cli", name="refund", situation="A refund.", steps=STEPS
    )
    row = await team.call(token, "memory.get", agent="cli", memory_key=PROCEDURE)
    return row, _digest(row["value"]["graph"])


async def _shared(org: str, namespace: str, key: str) -> list[dict[str, Any]]:
    """Every stored shared row of one key, tombstones included: the test's own read."""
    rows = await get_client().query_all(
        "SELECT value, toString(promotion_event) AS promotion_event, rationale, promoted_by,"
        " tombstoned_at FROM loom.shared"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
        " ORDER BY version SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": namespace, "key": key},
    )
    return [dict(r) for r in rows]


async def test_a_definition_item_outside_the_governed_scope_is_refused_at_submission(
    team: _Team,
) -> None:
    """Fails when a definition under an agent's own identity or outside `definition/`
    is stored in a plan, or is refused with another reason than `definition_scope`."""
    ann = team.token("ann", "writer")
    fact = await _fact(team, ann)
    report = f"report:{await _report_on(team, ann)}"
    cid = await _opened(team, ann, [f"memory:{fact['memory_id']}"])
    own = _definition(supports=[report])
    own["target"] = {**own["target"], "agent": "cli"}
    for item in (own, _definition("terms/arr", supports=[report])):
        refused = await _submit(team, ann, cid, [item])
        assert _refused(refused) == (422, "VALIDATION_FAILED", "definition_scope"), refused.text
        assert refused.json()["detail"]["item"] == "term"
    # A sentinel write lands; the correction holds no plan.
    await _fact(team, ann, key="pricing/sentinel", value="Seats are billed yearly.")
    head = (await _corrections.heads(team.org, team.ns))[cid]
    assert (head["version"], head["state"], head["plan"]) == (1, "open", "")
    # The governed row is admitted, and is served as a memory item that also changes
    # what the shared layer serves.
    got = await _submit(team, ann, cid, [_definition(supports=[report])])
    assert got.status_code == 200, got.text
    (item,) = got.json()["correction"]["plan"]
    assert (item["readers"], item["target"]["memory_type"]) == ("namespace", "definition")
    assert [a["kind"] for a in item["affects"]] == ["memory", "shared_definition"]
    assert item["affects"][1]["memory_key"] == "definition/arr"


async def test_a_definition_name_another_key_holds_refuses_the_plan(team: _Team) -> None:
    """Fails when a plan whose definition holds a name another shared definition holds
    is stored, or when the same clash arising after submission is published or leaves a
    row."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    report = f"report:{await _report_on(team, ann)}"

    async def promoted(key: str, value: dict[str, Any]) -> None:
        at = {"agent": "-", "memory_key": key}
        written = await team.call(bob, "memory.set", **at, memory_type="definition", value=value)
        await team.call(bob, "memory.promote", **at, approved_sha256=written["content_sha256"])

    await promoted("definition/revenue", {**ARR, "body": "The yearly run rate."})
    cid = await _opened(team, ann, [f"memory:{fact['memory_id']}"])
    refused = await _submit(team, ann, cid, [_definition(supports=[report])])
    assert (refused.status_code, refused.json()["detail"]["code"]) == (
        409,
        "DEFINITION_NAME_TAKEN",
    ), refused.text
    assert refused.json()["detail"]["item"] == "term"
    assert (await _corrections.heads(team.org, team.ns))[cid]["plan"] == ""
    # A name that is free at submission and taken before the accept.
    mrr = {"term": "MRR", "aliases": [], "body": "Revenue a month."}
    plan = [_definition("definition/mrr", value=mrr, supports=[report])]
    got = await _submit(team, ann, cid, plan)
    assert got.status_code == 200, got.text
    sha = got.json()["correction"]["plan_sha256"]
    await promoted("definition/monthly", {**mrr, "body": "The monthly run rate."})
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    answer = accepted.json()
    (outcome,) = answer["outcomes"]
    assert (outcome["state"], outcome["code"], outcome["promoted"]) == (
        "refused",
        "DEFINITION_NAME_TAKEN",
        False,
    )
    assert (answer["correction"]["plan_state"], answer["correction"]["applied_items"]) == (
        "awaiting_review",
        0,
    )
    # The sentinel above landed (the other definition); the refused item wrote nothing.
    gone = await team.send(bob, "memory.get", agent="-", memory_key="definition/mrr")
    assert gone.json()["found"] is False
    assert await _shared(team.org, team.ns, "definition/mrr") == []


async def test_a_procedure_item_goes_through_procedure_revise(team: _Team) -> None:
    """Fails when the procedure's revision history lacks the revision or the reason
    `correction:<id>:<item>`, the row version lacks the trace or the reviewer, or `get`
    does not serve the procedure and the proposed steps."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    before, digest = await _procedure(team, ann)
    report = f"report:{await _report_on(team, ann, PROCEDURE)}"
    cid = await _opened(team, ann, [report])
    wrong = await _submit(team, ann, cid, [_steps("0" * 16, supports=[report])])
    assert _refused(wrong) == (409, "PRECONDITION_FAILED", "target_changed"), wrong.text
    assert wrong.json()["detail"]["current_digest"] == digest
    got = await _submit(team, ann, cid, [_steps(digest, supports=[report])])
    assert got.status_code == 200, got.text
    sha = got.json()["correction"]["plan_sha256"]
    (item,) = (await _read(team, bob, cid))["plan"]
    assert (item["action"], item["target_changed"], item["readers"]) == (
        "procedure",
        False,
        "namespace",
    )
    assert item["target"]["graph_digest"] == digest
    assert (item["existing"]["revision"], item["existing"]["digest"]) == (1, digest)
    assert (item["existing"]["steps"], item["proposed_steps"]) == (
        STEPS,
        [STEPS[0], "Ask a manager", STEPS[1]],
    )
    assert item["affects"] == [
        {
            "kind": "procedure",
            "memory_id": "",
            "memory_key": PROCEDURE,
            "version_text": "",
            "revision": 1,
        }
    ]
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    (outcome,) = accepted.json()["outcomes"]
    assert (outcome["state"], outcome["memory_key"], outcome["revision"], outcome["digest"]) == (
        "applied",
        PROCEDURE,
        2,
        _digest(LONGER),
    )
    assert accepted.json()["correction"]["plan_state"] == "applied"
    now = await team.call(ann, "memory.get", agent="cli", memory_key=PROCEDURE)
    trace = f"correction:{cid}:steps"
    assert now["version_text"] == outcome["version_text"] != before["version_text"]
    assert now["value"]["steps"] == [STEPS[0], "Ask a manager", STEPS[1]]
    revision = now["value"]["revisions"][-1]
    assert (revision["revision"], revision["reason"], revision["digest"], revision["by"]) == (
        2,
        trace,
        _digest(LONGER),
        "cli",
    )
    assert (now["source_trace"], now["actor"]) == (trace, f"human:{team.name('bob')}")
    assert (now["agent"], now["user_id"], now["session_id"]) == ("cli", "-", "-")
    # A second accept writes no second revision.
    again = await _accept(team, team.token("cat", "admin"), cid, sha)
    assert _refused(again) == (409, "PRECONDITION_FAILED", "state"), again.text
    after = await team.call(ann, "memory.get", agent="cli", memory_key=PROCEDURE)
    assert after["version_text"] == now["version_text"]


async def test_a_procedure_changed_since_the_plan_makes_it_stale(team: _Team) -> None:
    """Fails when a plan whose procedure was revised, or is gone, since it was written
    revises it, or names another reason than `target_changed` and `target_not_found`."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    _, digest = await _procedure(team, ann)
    report = f"report:{await _report_on(team, ann, PROCEDURE)}"
    stale = []
    for moves in ("revised", "deleted"):
        if moves == "deleted":
            _, digest = await _procedure(team, ann)
        cid = await _opened(team, ann, [report, await _run_ref(team, ann)])
        got = await _submit(team, ann, cid, [_steps(digest, supports=[report])])
        assert got.status_code == 200, got.text
        key = {"agent": "cli", "memory_key": PROCEDURE}
        if moves == "revised":
            other = _graph(STEPS[0], "Tell the customer", STEPS[1])
            await team.call(ann, "procedure.revise", **key, graph=other)
        else:
            await team.call(ann, "memory.delete", **key)
        held = await team.send(ann, "memory.get", **key)
        refused = await _accept(team, bob, cid, got.json()["correction"]["plan_sha256"])
        assert _refused(refused) == (409, "PRECONDITION_FAILED", "stale"), refused.text
        stale.append(refused.json()["detail"]["items"])
        assert (await _read(team, bob, cid))["plan_state"] == "stale"
        # The procedure is as the other write left it.
        assert (await team.send(ann, "memory.get", **key)).json() == held.json()
    assert stale == [
        [{"item": "steps", "reason": "target_changed"}],
        [{"item": "steps", "reason": "target_not_found"}],
    ]


async def test_a_procedure_items_outcome_says_it_is_under_test(team: _Team) -> None:
    """Fails when a revision the accept opened does not read `under_test`, or when
    proposing the accepted graph again, which withdraws the revision under test, does."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    first, digest = await _procedure(team, ann)
    report = f"report:{await _report_on(team, ann, PROCEDURE)}"
    cid, sha = await _awaiting(team, ann, [_steps(digest, supports=[report])], [report])
    opened = await _accept(team, bob, cid, sha)
    assert opened.status_code == 200, opened.text
    (outcome,) = opened.json()["outcomes"]
    assert (outcome["state"], outcome["under_test"], outcome["revision"]) == ("applied", True, 2)
    # The graph the procedure served before is proposed again.
    back = _steps(_digest(LONGER), supports=[report], value=first["value"]["graph"])
    inputs = [report, await _run_ref(team, ann)]
    cid, sha = await _awaiting(team, ann, [back], inputs)
    withdrawn = await _accept(team, bob, cid, sha)
    assert withdrawn.status_code == 200, withdrawn.text
    (outcome,) = withdrawn.json()["outcomes"]
    assert (outcome["state"], outcome["under_test"], outcome["revision"]) == ("applied", False, 3)
    now = await team.call(ann, "memory.get", agent="cli", memory_key=PROCEDURE)
    assert now["value"]["steps"] == STEPS and "pending_revision" not in now["value"]


async def test_a_rejected_topology_refuses_the_plan_at_submission(team: _Team) -> None:
    """Fails when a plan that proposes a graph the procedure's evaluation rejected is
    stored, or the refusal does not name the revision that rejected it."""
    ann = team.token("ann", "writer")
    row, digest = await _procedure(team, ann)
    rejected = {"digest": _digest(LONGER), "revision": 2, "before": 0.9, "after": 0.4}
    await team.call(
        ann,
        "memory.set",
        agent="cli",
        memory_key=PROCEDURE,
        memory_type="procedural",
        tags=["procedure"],
        value={**row["value"], "rejected": [rejected]},
    )
    report = f"report:{await _report_on(team, ann, PROCEDURE)}"
    cid = await _opened(team, ann, [report])
    refused = await _submit(team, ann, cid, [_steps(digest, supports=[report])])
    assert _refused(refused) == (422, "VALIDATION_FAILED", "rejected_topology"), refused.text
    detail = refused.json()["detail"]
    assert (detail["item"], detail["revision"]) == ("steps", 2)
    same = await _submit(team, ann, cid, [_steps(digest, supports=[report], value=_graph(*STEPS))])
    assert _refused(same) == (422, "VALIDATION_FAILED", "no_change"), same.text
    broken = {"nodes": LONGER["nodes"], "edges": [{"src": "n1", "dst": "missing"}]}
    invalid = await _submit(team, ann, cid, [_steps(digest, supports=[report], value=broken)])
    assert _refused(invalid) == (422, "VALIDATION_FAILED", ""), invalid.text
    assert "missing" in invalid.json()["detail"]["message"]
    assert (await _corrections.heads(team.org, team.ns))[cid]["plan"] == ""


async def test_a_plan_with_a_fact_a_definition_and_a_procedure_applies_each_once(
    team: _Team,
) -> None:
    """Fails when a plan of the three kinds is not `applied` in plan order, a key holds
    two versions with its item's trace, the shared layer holds another row than the
    promoted one, or a refused definition stops the items after it."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    _, digest = await _procedure(team, ann)
    report = f"report:{await _report_on(team, ann)}"
    plan = [
        _revise(fact, citations=[_cite(document)]),
        _definition(supports=[report]),
        _steps(digest, supports=[report]),
    ]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    answer = accepted.json()
    assert (answer["correction"]["plan_state"], answer["correction"]["applied_items"]) == (
        "applied",
        3,
    )
    by_item = {o["item"]: o for o in answer["outcomes"]}
    assert [o["item"] for o in answer["outcomes"]] == ["price", "term", "steps"]
    assert all(o["state"] == "applied" for o in answer["outcomes"])
    assert (by_item["term"]["promoted"], by_item["price"]["promoted"]) == (True, False)
    assert by_item["steps"]["under_test"] is True
    # The definition's row: the reviewer's, derived, with the trace and no expiry.
    served = await team.call(bob, "memory.provenance", agent="-", memory_key="definition/arr")
    assert (served["source_trace"], served["actor"], served["source_class"]) == (
        f"correction:{cid}:term",
        f"human:{team.name('bob')}",
        "derived",
    )
    row = await _row(team.org, team.ns, "definition/arr")
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")
    assert (row["memory_type"], row["expires_at"]) == ("definition", None)
    (shared,) = await _shared(team.org, team.ns, "definition/arr")
    assert (json.loads(shared["value"]), shared["promotion_event"], shared["rationale"]) == (
        ARR,
        by_item["term"]["promotion_event"],
        f"correction:{cid}:term",
    )
    assert shared["promoted_by"] == f"human:{team.name('bob')}"
    listed = await team.call(bob, "memory.definitions.list")
    assert [d["memory_key"] for d in listed["definitions"]] == ["definition/arr"]
    again = await _accept(team, team.token("cat", "admin"), cid, sha)
    assert _refused(again) == (409, "PRECONDITION_FAILED", "state"), again.text
    for key in ("pricing/plan", "definition/arr", PROCEDURE):
        assert len(await _history(team.org, key, team.ns)) == 1, key
    assert len(await _shared(team.org, team.ns, "definition/arr")) == 1


async def test_redacting_the_published_procedure_version_blanks_the_plan_item(
    team: _Team,
) -> None:
    """Fails when `get` still serves the proposed graph after the row version the
    revision wrote was redacted, or when the redaction of another version blanks it."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    before, digest = await _procedure(team, ann)
    report = f"report:{await _report_on(team, ann, PROCEDURE)}"
    cid, sha = await _awaiting(team, ann, [_steps(digest, supports=[report])], [report])
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    (outcome,) = accepted.json()["outcomes"]
    key = {"agent": "cli", "memory_key": PROCEDURE}
    # A later revision, so the published version is no longer the head.
    await team.call(
        ann, "procedure.revise", **key, graph=_graph(STEPS[0], "Tell the customer", STEPS[1])
    )
    first = await team.call(
        bob,
        "memory.redact",
        memory_id=before["memory_id"],
        version=before["version_text"],
        reason="wrong text",
    )
    assert first["redacted"] is True
    (item,) = (await _read(team, bob, cid))["plan"]
    assert (item["proposed"], item["redacted"]) == (LONGER, False)
    scrubbed = await team.call(
        bob,
        "memory.redact",
        memory_id=before["memory_id"],
        version=outcome["version_text"],
        reason="wrong text",
    )
    assert scrubbed["redacted"] is True
    seen = await _read(team, bob, cid)
    (item,) = seen["plan"]
    assert (item["proposed"], item["redacted"], item["proposed_steps"]) == (None, True, [])
    assert (seen["plan_sha256"], seen["plan_state"]) == (sha, "applied")
    assert "Ask a manager" not in json.dumps(
        (await _corrections.heads(team.org, team.ns))[cid], default=str
    )


async def test_a_report_on_the_procedure_may_be_named_in_resolves(team: _Team) -> None:
    """Fails when a report on the procedure a `procedure` item revises, or on the row a
    definition item revises, is refused in `resolves`, or a report on another row is
    admitted."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    _, digest = await _procedure(team, ann)
    await _fact(team, ann)
    on_procedure = await _report_on(team, ann, PROCEDURE)
    elsewhere = await _report_on(team, ann, "pricing/plan")
    key = {"agent": "-", "memory_key": "definition/arr"}
    written = await team.call(bob, "memory.set", **key, memory_type="definition", value=ARR)
    await team.call(bob, "memory.promote", **key, approved_sha256=written["content_sha256"])
    definition = await team.call(bob, "memory.get", **key)
    filed = await team.call(
        ann,
        "knowledge.reports.submit",
        agent="-",
        kind="incorrect",
        target_kind="memory",
        target_key="definition/arr",
        problem="This is wrong.",
    )
    on_definition = str(filed["report_id"])
    refs = [f"report:{r}" for r in (on_procedure, elsewhere, on_definition)]
    cid = await _opened(team, ann, refs)
    steps = _steps(digest, supports=refs[:2])
    refused = await _submit(team, ann, cid, [{**steps, "resolves": [elsewhere]}])
    assert _refused(refused) == (
        422,
        "VALIDATION_FAILED",
        "report_not_resolved_by_plan",
    ), refused.text
    term = _revise(definition, "term", value={**ARR, "body": "Revenue each year."})
    plan = [
        {**steps, "resolves": [on_procedure]},
        {**term, "supports": [refs[2]], "resolves": [on_definition]},
    ]
    got = await _submit(team, ann, cid, plan)
    assert got.status_code == 200, got.text
    served = got.json()["correction"]["plan"]
    assert [item["resolves"] for item in served] == [[on_procedure], [on_definition]]


# In process, as above: the accept is stopped between a path's two steps.


async def _kinds_in_process(
    monkeypatch: pytest.MonkeyPatch, org: str, *, definition: bool = False
) -> tuple[str, str]:
    """A plan alice submitted, in process, of one definition item or one procedure
    item resting on a report: its id and its hash."""
    _as(monkeypatch, org, "alice", Role.WRITER)
    memory, report = await _fact_and_report(org)
    cid = (await _open(org, [f"memory:{memory.memory_id}"])).correction.correction_id
    item = _definition(supports=[f"report:{report}"])
    if not definition:
        await handle_procedure_add(
            ProcedureAddInput(
                org=org,
                namespace=NS,
                agent="cli",
                name="refund",
                situation="A refund.",
                steps=STEPS,
            )
        )
        item = _steps(_digest(_graph(*STEPS)), supports=[f"report:{report}"])
    closed = await corrections_app.handle_knowledge_corrections_close(
        KnowledgeCorrectionsCloseInput(
            org=org,
            namespace=NS,
            correction_id=cid,
            result="awaiting_review",
            reason=WORDS,
            plan=[item],
        )
    )
    return cid, closed.correction.plan_sha256


def _dies_once(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The first outcome write fails, as a process stopped after an item's write."""
    store = corrections_app.write_version
    failed: list[str] = []

    async def dies_once(row: dict[str, Any], *args: Any, **kw: Any) -> None:
        if not failed:
            failed.append(json.loads(row["outcomes"])[-1]["item"])
            raise ConnectionError("the process was killed")
        await store(row, *args, **kw)

    monkeypatch.setattr(corrections_app, "write_version", dies_once)
    return failed


def _counted_promotions(monkeypatch: pytest.MonkeyPatch, *, dies: bool = False) -> list[str]:
    """The hash each promotion approved; with `dies` the first is never made."""
    made: list[str] = []
    promote = memory_promote.handle_memory_promote

    async def counted(input: Any, **kw: Any) -> Any:
        made.append(str(input.approved_sha256))
        if dies and len(made) == 1:
            raise ConnectionError("the process was killed")
        return await promote(input, **kw)

    monkeypatch.setattr(memory_promote, "handle_memory_promote", counted)
    return made


@pytest.mark.usefixtures("rolled_out")
async def test_a_definition_item_is_served_only_after_its_promotion_with_the_written_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the shared layer serves the new text before the promotion answered,
    or the promotion names another hash than the written row's."""
    org = unique_org("corrd")
    cid, sha = await _kinds_in_process(monkeypatch, org, definition=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    promote = memory_promote.handle_memory_promote
    seen = []

    async def watched(input: Any, **kw: Any) -> Any:
        key = {"org": org, "namespace": NS, "agent": "-", "memory_key": "definition/arr"}
        written = await handle_memory_get(MemoryGetInput(**key))
        before = await _shared(org, NS, "definition/arr")
        seen.append((input.approved_sha256, written.content_sha256, input.rationale, before))
        return await promote(input, **kw)

    monkeypatch.setattr(memory_promote, "handle_memory_promote", watched)
    accepted = await _apply(org, cid, sha)
    (outcome,) = accepted.outcomes
    wanted = served_content_sha256(ARR)
    assert seen == [(wanted, wanted, f"correction:{cid}:term", [])]
    assert (outcome.state, outcome.promoted, outcome.content_sha256) == ("applied", True, wanted)
    (shared,) = await _shared(org, NS, "definition/arr")
    assert (json.loads(shared["value"]), shared["promotion_event"]) == (
        ARR,
        outcome.promotion_event,
    )
    assert accepted.correction.plan_state == "applied"


@pytest.mark.usefixtures("rolled_out")
async def test_a_definition_item_killed_before_its_promotion_is_promoted_by_the_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the retry of an accept stopped between a definition's write and its
    promotion writes a second row version or leaves the shared layer without the text."""
    org = unique_org("corrp")
    cid, sha = await _kinds_in_process(monkeypatch, org, definition=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    made = _counted_promotions(monkeypatch, dies=True)
    with pytest.raises(ConnectionError):
        await _apply(org, cid, sha)
    assert len(await _history(org, "definition/arr")) == 1
    assert await _shared(org, NS, "definition/arr") == []
    retried = await _apply(org, cid, sha)
    (outcome,) = retried.outcomes
    assert (retried.correction.plan_state, outcome.state, outcome.promoted) == (
        "applied",
        "applied",
        True,
    )
    (written,) = await _history(org, "definition/arr")
    assert (written["version"], written["content_sha256"]) == (
        outcome.version,
        outcome.content_sha256,
    )
    (shared,) = await _shared(org, NS, "definition/arr")
    assert (json.loads(shared["value"]), shared["promotion_event"]) == (
        ARR,
        outcome.promotion_event,
    )
    assert made == [outcome.content_sha256] * 2


@pytest.mark.usefixtures("rolled_out")
async def test_a_written_definition_is_promoted_when_another_item_is_stale_at_the_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the retry of an accept stopped between a definition's write and its
    promotion goes `stale` on another item and leaves the written definition out of the
    shared layer, or without its `applied` outcome."""
    org = unique_org("corrz")
    _as(monkeypatch, org, "alice", Role.WRITER)
    memory, report = await _fact_and_report(org)
    cid = (await _open(org, [f"memory:{memory.memory_id}"])).correction.correction_id
    supports = [f"report:{report}"]
    body = _plan_body(org, cid, memory, supports=supports)
    closed = await corrections_app.handle_knowledge_corrections_close(
        KnowledgeCorrectionsCloseInput(
            **body.model_dump(exclude={"plan"}),
            plan=[_definition(supports=supports), *(i.model_dump() for i in body.plan or [])],
        )
    )
    sha = closed.correction.plan_sha256
    _as(monkeypatch, org, "bob", Role.ADMIN)
    made = _counted_promotions(monkeypatch, dies=True)
    with pytest.raises(ConnectionError):
        await _apply(org, cid, sha)
    assert await _shared(org, NS, "definition/arr") == []
    # The fact the other item revises is edited before the retry.
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": "pricing/plan"}
    await memory_write.handle_memory_set(MemorySetInput(**key, value="The plan is $11 a month."))
    with pytest.raises(PreconditionFailedError) as stale:
        await _apply(org, cid, sha)
    assert (stale.value.status_code, stale.value.to_detail()["reason"]) == (409, "stale")
    head = (await _corrections.heads(org, NS))[cid]
    term, price = json.loads(head["outcomes"])
    assert head["plan_state"] == "stale"
    assert (price["item"], price["state"], price["reason"]) == ("price", "stale", "target_changed")
    assert (term["item"], term["state"], term["promoted"]) == ("term", "applied", True)
    (written,) = await _history(org, "definition/arr")
    assert (written["version"], written["content_sha256"]) == (
        term["version"],
        term["content_sha256"],
    )
    (shared,) = await _shared(org, NS, "definition/arr")
    assert (json.loads(shared["value"]), shared["promotion_event"]) == (
        ARR,
        term["promotion_event"],
    )
    assert made == [term["content_sha256"]] * 2
    # The fact keeps the other writer's text: the stale item wrote nothing.
    assert await _history(org, "pricing/plan") == []


@pytest.mark.usefixtures("rolled_out")
async def test_a_definition_item_killed_after_its_promotion_is_not_promoted_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the retry of an accept stopped between a definition's promotion and
    its outcome promotes again, so the shared key gains a second row for the content."""
    org = unique_org("corrs")
    cid, sha = await _kinds_in_process(monkeypatch, org, definition=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    made = _counted_promotions(monkeypatch)
    failed = _dies_once(monkeypatch)
    with pytest.raises(ConnectionError):
        await _apply(org, cid, sha)
    assert failed == ["term"] and len(made) == 1
    retried = await _apply(org, cid, sha)
    (outcome,) = retried.outcomes
    assert (retried.correction.plan_state, outcome.state, outcome.promoted) == (
        "applied",
        "applied",
        True,
    )
    assert len(made) == 1
    assert len(await _shared(org, NS, "definition/arr")) == 1
    assert len(await _history(org, "definition/arr")) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_a_procedure_item_killed_after_its_revision_is_found_by_its_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the retry of an accept whose outcome write failed after the revision
    records `refused` (the identical-graph refusal) or revises twice."""
    org = unique_org("corrg")
    cid, sha = await _kinds_in_process(monkeypatch, org)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    failed = _dies_once(monkeypatch)
    with pytest.raises(ConnectionError):
        await _apply(org, cid, sha)
    assert failed == ["steps"]
    retried = await _apply(org, cid, sha)
    (outcome,) = retried.outcomes
    assert retried.correction.plan_state == "applied"
    assert (outcome.state, outcome.revision, outcome.digest, outcome.under_test) == (
        "applied",
        2,
        _digest(LONGER),
        True,
    )
    (written,) = await _history(org, PROCEDURE)
    assert written["version"] == outcome.version
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": PROCEDURE}
    value = (await handle_memory_get(MemoryGetInput(**key))).value
    assert [r["revision"] for r in value["revisions"]] == [2]


@pytest.mark.usefixtures("rolled_out")
@pytest.mark.parametrize("lands", ["before the read", "after the read"])
async def test_a_procedure_revised_while_the_accept_revises_it_is_refused(
    monkeypatch: pytest.MonkeyPatch, lands: str
) -> None:
    """Fails when a revision that lands after the accept's recheck is revised over, or
    the item is stored `applied`: one that lands before the accept's own revision reads
    the row, and one that lands between that read and the write conditioned on it."""
    org = unique_org("corrm")
    cid, sha = await _kinds_in_process(monkeypatch, org)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": PROCEDURE}
    other = _graph(STEPS[0], "Tell the customer", STEPS[1])
    load = procedure_evolve._load_procedure_value
    moved: list[str] = []

    async def moves_once(*args: Any) -> Any:
        """The accept's first read of the row, with another writer's revision landing
        before it or after it; every later read is the plain one."""
        if moved:
            return await load(*args)
        moved.append("another writer")
        read = await load(*args) if lands == "after the read" else None
        await procedure_evolve.handle_procedure_revise(ProcedureReviseInput(**key, graph=other))
        return read or await load(*args)

    monkeypatch.setattr(procedure_evolve, "_load_procedure_value", moves_once)
    answered = await _apply(org, cid, sha)
    (outcome,) = answered.outcomes
    assert moved and answered.correction.plan_state == "awaiting_review"
    assert (outcome.state, outcome.code, outcome.reason) == (
        "refused",
        "PRECONDITION_FAILED",
        "target_changed",
    )
    # The served row holds the other writer's revision, not one the plan wrote over it.
    value = (await handle_memory_get(MemoryGetInput(**key))).value
    assert _digest(value["graph"]) == _digest(other)
    assert [r["revision"] for r in value["revisions"]] == [2]


@pytest.mark.usefixtures("rolled_out")
async def test_two_reviewers_accepting_a_procedure_item_at_once_revise_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the procedure holds two revisions, or two row versions with the
    item's trace, after two accepts ran at once."""
    org = unique_org("corrw")
    cid, sha = await _kinds_in_process(monkeypatch, org)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    answers = await asyncio.gather(
        *(_apply(org, cid, sha) for _ in range(2)), return_exceptions=True
    )
    done = [a for a in answers if not isinstance(a, Exception)]
    assert done, answers
    for late in (a for a in answers if isinstance(a, Exception)):
        # The second waited for the claim and found the plan applied, or did not get it.
        assert isinstance(late, PreconditionFailedError | OverloadedError), late
    assert done[0].correction.plan_state == "applied"
    # What is stored once both ended: one applied outcome, whichever accept wrote last.
    head = (await _corrections.heads(org, NS))[cid]
    (outcome,) = json.loads(head["outcomes"])
    assert (head["plan_state"], outcome["state"], outcome["revision"]) == ("applied", "applied", 2)
    assert len(await _history(org, PROCEDURE)) == 1
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": PROCEDURE}
    value = (await handle_memory_get(MemoryGetInput(**key))).value
    assert [r["revision"] for r in value["revisions"]] == [2] and value["revision"] == 2


# The report phase: each report a plan resolves is resolved on what its item published.


async def _report(team: _Team, token: str, report_id: str) -> dict[str, Any]:
    """One report as `token` reads it."""
    return dict((await team.call(token, "knowledge.reports.get", report_id=report_id))["report"])


async def _missing(team: _Team, token: str) -> str:
    """The id of a report with no target `token` filed: the knowledge is missing."""
    filed = await team.call(
        token, "knowledge.reports.submit", kind="missing", problem="No refund policy."
    )
    return str(filed["report_id"])


def _line(report_id: str, state: str, **held: str) -> dict[str, str]:
    """A report's line as the wire serves it."""
    line = {"report_id": report_id, "state": state}
    return {**line, "resolution_revision": "", "reason": "", "item": "", **held}


async def _reported_fact(team: _Team, author: str) -> tuple[str, str, str, dict[str, Any]]:
    """A plan of one `revise` of a fact `author` reported, cited from the handbook and
    naming the report in `resolves`: its id, its hash, the report and the fact."""
    fact = await _fact(team, author)
    document = await _handbook(team, author)
    report = await _report_on(team, author)
    revise = _revise(
        fact, citations=[_cite(document)], supports=[f"report:{report}"], resolves=[report]
    )
    cid, sha = await _awaiting(team, author, [revise], [f"report:{report}"])
    return cid, sha, report, fact


async def test_the_report_is_resolved_on_the_published_revision(team: _Team) -> None:
    """Fails when the report is not resolved, its resolution names another revision than
    the one the item published, the line differs from the report, or `get` serves a
    line before an accept ran."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, report, fact = await _reported_fact(team, ann)
    assert (await _read(team, bob, cid))["reports"] == []
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    answer = accepted.json()
    (outcome,) = answer["outcomes"]
    assert outcome["state"] == "applied" and outcome["version_text"] != fact["version_text"]
    resolved = _line(report, "resolved", resolution_revision=outcome["version_text"])
    assert answer["reports"] == [resolved] == answer["correction"]["reports"]
    assert (answer["correction"]["plan_state"], answer["correction"]["actions"]) == ("applied", [])
    assert (await _read(team, ann, cid))["reports"] == [resolved]
    stored = await _report(team, bob, report)
    assert (stored["state"], stored["resolution_revision"], stored["version"]) == (
        "resolved",
        outcome["version_text"],
        2,
    )
    # The report's version is the reviewer's own write, and the lines live in `outcomes`.
    row = await reports_store.latest(team.org, team.ns, report)
    assert row is not None and team.name("bob") in row["written_by"]
    head = await corrections_store.latest(team.org, team.ns, cid)
    assert head is not None and json.loads(head["outcomes"])[-1] == resolved
    assert team.name("bob") in head["actor"]


async def test_a_partly_applied_plan_leaves_the_report_open_and_names_the_item(
    team: _Team,
) -> None:
    """Fails when a report is resolved while an item that lists it is refused, the line
    does not name that item, or the repeat that publishes the item leaves it open."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    report = await _report_on(team, ann)
    cited = [_cite(document)]
    plan = [
        _revise(fact, citations=cited, resolves=[report]),
        _add("pricing/b", "b", value="The mark is zq-held-phrase here.", citations=cited)
        | {"resolves": [report]},
    ]
    cid, sha = await _awaiting(team, ann, plan, [f"report:{report}"])
    banned = await team.call(
        bob,
        "blacklist.add",
        pattern="zq-held-phrase",
        pattern_type="substring",
        scope="namespace",
        reason="consent",
        created_by="bob",
    )
    first = await _accept(team, bob, cid, sha)
    assert first.status_code == 200, first.text
    answer = first.json()
    assert [(o["item"], o["state"]) for o in answer["outcomes"]] == [
        ("price", "applied"),
        ("b", "refused"),
    ]
    assert answer["reports"] == [_line(report, "open", reason="item_refused", item="b")]
    assert answer["correction"]["plan_state"] == "partly_applied"
    assert answer["correction"]["actions"] == ["cancel", "apply"]
    held = await _report(team, bob, report)
    assert (held["state"], held["version"], held["resolution_revision"]) == ("open", 1, "")
    await team.call(bob, "blacklist.remove", pattern_id=banned["pattern_id"])
    second = await _accept(team, bob, cid, sha)
    assert second.status_code == 200, second.text
    again = second.json()
    price = next(o for o in again["outcomes"] if o["item"] == "price")
    assert again["reports"] == [
        _line(report, "resolved", resolution_revision=price["version_text"])
    ]
    assert again["correction"]["plan_state"] == "applied"
    assert (await _report(team, bob, report))["resolution_revision"] == price["version_text"]


async def test_a_report_without_a_target_is_resolved_on_the_added_row(team: _Team) -> None:
    """Fails when a report with no target is admitted on a `revise` item or an `add` in
    a user's scope, the refusal lacks the item and the entry's index, the report's
    stored reference is not the added row's key and agent, or its revision is not the
    published one."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    missing = await _missing(team, ann)
    cited = [_cite(document)]
    cid = await _opened(team, ann, [f"report:{missing}"])
    own = _add("pricing/refund", citations=cited, resolves=[missing])
    own["target"] = {**own["target"], "user_id": "u1"}
    for plan in ([_revise(fact, citations=cited, resolves=[missing])], [own]):
        refused = await _submit(team, ann, cid, plan)
        assert _refused(refused) == (
            422,
            "VALIDATION_FAILED",
            "report_not_resolved_by_plan",
        ), refused.text
        detail = refused.json()["detail"]
        assert (detail["item"], detail["index"]) == (plan[0]["item"], 0)
    got = await _submit(
        team, ann, cid, [_add("pricing/refund", citations=cited, resolves=[missing])]
    )
    assert got.status_code == 200, got.text
    accepted = await _accept(team, bob, cid, got.json()["correction"]["plan_sha256"])
    assert accepted.status_code == 200, accepted.text
    answer = accepted.json()
    (outcome,) = answer["outcomes"]
    assert answer["reports"] == [
        _line(missing, "resolved", resolution_revision=outcome["version_text"])
    ]
    assert answer["correction"]["plan_state"] == "applied"
    stored = await _report(team, bob, missing)
    assert (
        stored["state"],
        stored["resolution_kind"],
        stored["resolution_key"],
        stored["resolution_agent"],
        stored["resolution_revision"],
    ) == ("resolved", "memory", "pricing/refund", "cli", outcome["version_text"])
    added = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/refund")
    assert added["version_text"] == outcome["version_text"]


async def test_a_resolve_the_report_record_refuses_keeps_its_reason(team: _Team) -> None:
    """Fails when a report on a row whose promoted shared copy holds the older text is
    resolved, the line is not `open` with `awaits_promotion`, the publication is undone,
    or the repeat after the promotion leaves the report open."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    key = {"agent": "cli", "memory_key": "pricing/plan"}
    await team.call(bob, "memory.promote", **key, approved_sha256=fact["content_sha256"])
    cid, sha, report, fact = await _reported_fact(team, ann)
    first = await _accept(team, bob, cid, sha)
    assert first.status_code == 200, first.text
    answer = first.json()
    (outcome,) = answer["outcomes"]
    assert outcome["state"] == "applied"
    assert answer["reports"] == [_line(report, "open", reason="awaits_promotion")]
    assert (answer["correction"]["plan_state"], answer["correction"]["applied_items"]) == (
        "partly_applied",
        1,
    )
    assert answer["correction"]["actions"] == ["cancel", "apply"]
    # The publication stands, and the report is as it was filed.
    row = await _row(team.org, team.ns, "pricing/plan")
    assert str(row["version"]) == outcome["version_text"] and "$12" in str(row["value"])
    assert (await _report(team, bob, report))["version"] == 1
    # The shared copy is promoted from the published text: the same accept settles the line.
    await team.call(bob, "memory.promote", **key, approved_sha256=outcome["content_sha256"])
    second = await _accept(team, bob, cid, sha)
    assert second.status_code == 200, second.text
    again = second.json()
    assert again["outcomes"] == answer["outcomes"]
    assert again["reports"] == [
        _line(report, "resolved", resolution_revision=outcome["version_text"])
    ]
    assert again["correction"]["plan_state"] == "applied"
    assert len(await _versions_of(team.org, team.ns, "pricing/plan", cid)) == 1


async def _versions_of(org: str, namespace: str, key: str, cid: str) -> list[dict[str, Any]]:
    """Every stored version of `key` the correction `cid` published."""
    return [v for v in await _history(org, key, namespace) if cid in v["source_trace"]]


async def test_a_dismissed_report_settles_the_plan(team: _Team) -> None:
    """Fails when a report someone dismissed keeps the plan open, is resolved by the
    accept, or gains a version from it."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, report, _ = await _reported_fact(team, ann)
    await team.call(
        bob, "knowledge.reports.update", report_id=report, action="dismiss", reason="Not a defect."
    )
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    answer = accepted.json()
    assert answer["reports"] == [_line(report, "dismissed")]
    assert answer["correction"]["plan_state"] == "applied"
    stored = await _report(team, bob, report)
    assert (stored["state"], stored["version"], stored["resolution_revision"]) == (
        "dismissed",
        2,
        "",
    )


async def test_a_repeated_accept_resolves_once(team: _Team) -> None:
    """Fails when a repeat of the accept gives the report a second version from the
    plan, changes its resolution, or publishes the applied item again."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    report = await _report_on(team, ann)
    cited = [_cite(document)]
    plan = [
        _revise(fact, citations=cited, resolves=[report]),
        _add("pricing/b", "b", value="The mark is zq-kept-phrase here.", citations=cited),
    ]
    cid, sha = await _awaiting(team, ann, plan, [f"report:{report}"])
    await team.call(
        bob,
        "blacklist.add",
        pattern="zq-kept-phrase",
        pattern_type="substring",
        scope="namespace",
        reason="consent",
        created_by="bob",
    )
    answers = []
    for _ in range(2):
        got = await _accept(team, bob, cid, sha)
        assert got.status_code == 200, got.text
        answers.append(got.json())
    first, second = answers
    price = first["outcomes"][0]
    resolved = _line(report, "resolved", resolution_revision=price["version_text"])
    # The report's item is applied: it is resolved while the plan's other item is refused.
    assert first["reports"] == [resolved] == second["reports"]
    assert [a["correction"]["plan_state"] for a in answers] == ["partly_applied"] * 2
    assert second["outcomes"][0] == price
    stored = await _report(team, bob, report)
    assert (stored["version"], stored["resolution_revision"]) == (2, price["version_text"])
    assert len(await _versions_of(team.org, team.ns, "pricing/plan", cid)) == 1


async def test_the_first_scenario_end_to_end(team: _Team) -> None:
    """Fails when a fact one person reported, another investigated against a shared
    document and an independent admin accepted is not served corrected to a later
    search, or its report is not resolved on the revision that search is served."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    # An admin reads a report someone else filed: the investigator is one.
    cat, dan = team.token("cat", "writer"), team.token("dan", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    report = await _report_on(team, cat)
    cid = await _opened(team, dan, [f"report:{report}"])
    read = [f"document:{document['uri']}@{document['revision']}", f"memory:{fact['memory_id']}"]
    staged = await team.send(
        dan,
        "knowledge.corrections.checkpoint",
        correction_id=cid,
        stage="read",
        outcome="completed",
        inspected=read,
    )
    assert staged.status_code == 200, staged.text
    revise = _revise(fact, citations=[_cite(document)], supports=[f"report:{report}"])
    got = await _submit(team, dan, cid, [{**revise, "resolves": [report]}])
    assert got.status_code == 200, got.text
    sha = got.json()["correction"]["plan_sha256"]
    # The author does not accept their own plan; an independent admin does.
    own = await _accept(team, dan, cid, sha)
    assert _refused(own) == (403, "AUTH_INSUFFICIENT", "actor"), own.text
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    answer = accepted.json()
    (outcome,) = answer["outcomes"]
    assert answer["correction"]["plan_state"] == "applied"
    assert answer["reports"] == [
        _line(report, "resolved", resolution_revision=outcome["version_text"])
    ]
    deadline = time.monotonic() + 30
    while True:
        found = await team.call(cat, "memory.search", agent="cli", query="what the plan costs")
        hits = [hit for hit in found["results"] if hit["memory_key"] == "pricing/plan"]
        if hits or time.monotonic() > deadline:
            break
        await asyncio.sleep(0.5)
    assert len(hits) == 1 and "The plan is $12 a month." in hits[0]["content_excerpt"], found
    assert "$10" not in json.dumps(found)
    served = await team.call(cat, "memory.get", agent="cli", memory_key="pricing/plan")
    mine = await _report(team, cat, report)
    assert (mine["state"], mine["resolution_revision"]) == ("resolved", served["version_text"])
    assert served["source_trace"] == f"correction:{cid}:price"


# In process, as above: the procedure's evaluation and the failures of the report phase.


async def _reported_in_process(
    monkeypatch: pytest.MonkeyPatch, org: str, *, procedure: bool = False
) -> tuple[str, str, str]:
    """A plan alice submitted, in process, that revises a fact, or with `procedure` a
    procedure, and names a report on it in `resolves`: its id, its hash and the report."""
    _as(monkeypatch, org, "alice", Role.WRITER)
    memory, report = await _fact_and_report(org)
    if not procedure:
        cid = (await _open(org, [f"report:{report}"])).correction.correction_id
        body = _plan_body(org, cid, memory, supports=[f"report:{report}"], resolves=[report])
        closed = await corrections_app.handle_knowledge_corrections_close(body)
        return cid, closed.correction.plan_sha256, report
    await handle_procedure_add(
        ProcedureAddInput(
            org=org, namespace=NS, agent="cli", name="refund", situation="A refund.", steps=STEPS
        )
    )
    filed = await corrections_tests.reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(
            org=org,
            namespace=NS,
            agent="cli",
            kind="outdated",
            target_kind="memory",
            target_key=PROCEDURE,
            problem="A step is missing.",
        )
    )
    on_steps = str(filed.report_id)
    cid = (await _open(org, [f"report:{on_steps}"])).correction.correction_id
    item = _steps(_digest(_graph(*STEPS)), supports=[f"report:{on_steps}"], resolves=[on_steps])
    closed = await corrections_app.handle_knowledge_corrections_close(
        KnowledgeCorrectionsCloseInput(
            org=org,
            namespace=NS,
            correction_id=cid,
            result="awaiting_review",
            reason=WORDS,
            plan=[item],
        )
    )
    return cid, closed.correction.plan_sha256, on_steps


async def _stored_report(org: str, report_id: str) -> dict[str, Any]:
    row = await reports_store.latest(org, NS, report_id)
    assert row is not None
    return row


async def _evaluated(monkeypatch: pytest.MonkeyPatch, org: str, *, after_ok: int) -> str:
    """The verdict of the procedure's evaluation on a ledger where the graph before
    succeeded on 8 runs of 10 and the revision under test on `after_ok` of 10."""
    runs = AsyncMock(return_value={1: (10, 8), 2: (10, after_ok)})
    monkeypatch.setattr(procedure_ledger, "stats_by_revision", runs)
    monkeypatch.setattr(procedure_ledger, "cost_by_revision", AsyncMock(return_value={}))
    out = await procedure_evolve.handle_procedure_evolve(
        ProcedureEvolveInput(
            org=org, namespace=NS, agent="cli", memory_key=PROCEDURE, gate_mode="margin"
        )
    )
    return str(out.gate)


@pytest.mark.usefixtures("rolled_out")
async def test_a_report_on_a_procedure_under_test_stays_open_with_that_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a report on a procedure is resolved while its revision is under test,
    the line names another reason than `under_test`, or the accept after the
    evaluation accepted the revision does not resolve it on the version the row is
    served at then."""
    org = unique_org("corru")
    cid, sha, report = await _reported_in_process(monkeypatch, org, procedure=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    first = await _apply(org, cid, sha)
    (outcome,) = first.outcomes
    assert (outcome.state, outcome.under_test) == ("applied", True)
    assert [line.model_dump() for line in first.reports] == [
        _line(report, "open", reason="under_test")
    ]
    assert first.correction.plan_state == "partly_applied"
    assert "apply" in first.correction.actions
    assert (await _stored_report(org, report))["state"] == "open"
    assert await _evaluated(monkeypatch, org, after_ok=9) == "accept"
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": PROCEDURE}
    served = await handle_memory_get(MemoryGetInput(**key))
    # The evaluation rewrote the row: the version the accept published is not served.
    assert served.version != outcome.version and "pending_revision" not in served.value
    second = await _apply(org, cid, sha)
    assert [line.model_dump() for line in second.reports] == [
        _line(report, "resolved", resolution_revision=str(served.version))
    ]
    assert second.correction.plan_state == "applied"
    assert second.outcomes == first.outcomes
    stored = await _stored_report(org, report)
    assert (stored["state"], stored["resolution_revision"]) == ("resolved", str(served.version))
    assert len(await _history(org, PROCEDURE)) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_a_reverted_procedure_revision_leaves_the_report_open_as_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a report on a procedure whose revision the evaluation reverted is
    resolved, the line names another reason than `revision_replaced`, or the plan stays
    open once someone dismissed the report."""
    org = unique_org("corrv")
    cid, sha, report = await _reported_in_process(monkeypatch, org, procedure=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    await _apply(org, cid, sha)
    assert await _evaluated(monkeypatch, org, after_ok=1) == "revert"
    second = await _apply(org, cid, sha)
    assert [line.model_dump() for line in second.reports] == [
        _line(report, "open", reason="revision_replaced")
    ]
    assert second.correction.plan_state == "partly_applied"
    assert (await _stored_report(org, report))["state"] == "open"
    # The line cannot settle through the plan: the report's own op closes it.
    await corrections_tests.reports_app.handle_knowledge_reports_update(
        KnowledgeReportsUpdateInput(
            org=org, namespace=NS, report_id=report, action="dismiss", reason="Reverted."
        )
    )
    third = await _apply(org, cid, sha)
    assert [line.model_dump() for line in third.reports] == [_line(report, "dismissed")]
    assert third.correction.plan_state == "applied"


@pytest.mark.usefixtures("rolled_out")
async def test_a_resolve_that_fails_after_publication_is_retried_by_the_next_accept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a report update that fails once fails the accept, the plan reads
    `applied` before the retry, the publication is repeated, or the report stays open
    after the retry."""
    org = unique_org("corrf")
    cid, sha, report = await _reported_in_process(monkeypatch, org)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    update = corrections_tests.reports_app.handle_knowledge_reports_update
    failed: list[str] = []

    async def fails_once(input: KnowledgeReportsUpdateInput) -> Any:
        if not failed:
            failed.append(input.report_id)
            raise ConnectionError("the store did not answer")
        return await update(input)

    monkeypatch.setattr(
        corrections_tests.reports_app, "handle_knowledge_reports_update", fails_once
    )
    first = await _apply(org, cid, sha)
    assert failed == [report]
    (outcome,) = first.outcomes
    assert outcome.state == "applied"
    assert [line.model_dump() for line in first.reports] == [
        _line(report, "open", reason="resolve_failed")
    ]
    assert first.correction.plan_state == "partly_applied"
    assert (await _stored_report(org, report))["state"] == "open"
    retried = await _apply(org, cid, sha)
    assert retried.outcomes == first.outcomes
    assert [line.model_dump() for line in retried.reports] == [
        _line(report, "resolved", resolution_revision=str(outcome.version))
    ]
    assert retried.correction.plan_state == "applied"
    stored = await _stored_report(org, report)
    assert (stored["state"], stored["resolution_revision"], stored["version"]) == (
        "resolved",
        str(outcome.version),
        2,
    )
    assert len(await _history(org, "pricing/plan")) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_an_accept_killed_after_the_resolve_reads_the_report_as_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the retry of an accept that resolved the report and stopped before
    it stored the line calls the resolve again, or does not read the line `resolved`
    on the report's own revision."""
    org = unique_org("corrl")
    cid, sha, report = await _reported_in_process(monkeypatch, org)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    update = corrections_tests.reports_app.handle_knowledge_reports_update
    resolves: list[str] = []

    async def counted(input: KnowledgeReportsUpdateInput) -> Any:
        resolves.append(input.report_id)
        return await update(input)

    monkeypatch.setattr(corrections_tests.reports_app, "handle_knowledge_reports_update", counted)
    store = corrections_app.write_version
    dropped: list[int] = []

    async def drops_the_lines(row: dict[str, Any], *args: Any, **kw: Any) -> None:
        # The process stops after the report's own write and before the lines are sent.
        lines = [o for o in json.loads(row["outcomes"]) if "report_id" in o]
        if lines and not dropped:
            dropped.append(int(row["version"]))
            raise ConnectionError("the process was killed")
        await store(row, *args, **kw)

    monkeypatch.setattr(corrections_app, "write_version", drops_the_lines)
    with pytest.raises(ConnectionError):
        await _apply(org, cid, sha)
    assert resolves == [report] and len(dropped) == 1
    resolved = await _stored_report(org, report)
    assert (resolved["state"], resolved["version"]) == ("resolved", 2)
    head = (await _corrections.heads(org, NS))[cid]
    assert head["plan_state"] == "partly_applied"
    assert [o["item"] for o in json.loads(head["outcomes"])] == ["price"]
    retried = await _apply(org, cid, sha)
    assert resolves == [report]
    assert [line.model_dump() for line in retried.reports] == [
        _line(report, "resolved", resolution_revision=resolved["resolution_revision"])
    ]
    assert retried.correction.plan_state == "applied"
    assert retried.outcomes[0].version_text == resolved["resolution_revision"]
    assert (await _stored_report(org, report))["version"] == 2
