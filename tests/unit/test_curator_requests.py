"""`curator.opinions_request`: the plan it answers, what it refuses and what a filed
request writes.

The handler runs over a world the test holds: the prerequisites' reads, the namespace's
mode, its request rows, its proposals and their texts, the stored opinions, the lease
and the two writes (the request row and the audit row) are answered or recorded by the
test. The statement that reads the chosen rows is run on clickhouse-local against the
real `loom.memory`.
"""

from __future__ import annotations

import json
import math
import time
from contextlib import asynccontextmanager
from typing import Any

import pytest
from pydantic import ValidationError

from server.core import pg
from server.core.errors import OverloadedError, PreconditionFailedError
from server.core.leases import LeaseBusy
from server.identity.api.models_namespace_guide import NamespaceGuideGetOutput
from server.memory.api.models_curator import CuratorOpinionsRequestInput
from server.memory.app import curator_gates, curator_opinions, curator_status
from server.memory.app import curator_requests as requests
from server.memory.domain import curator as codes
from server.memory.domain import curator_prompts as prompts
from server.memory.domain.prompt_fence import new_nonce
from server.memory.store import curator as store
from server.memory.store import pg_memory
from server.observability import cost_accumulator
from server.settings import settings
from server.settings.budgets import llm_max_tokens
from server.tasks.app import run
from server.tasks.domain.session_runs import (
    PASS_AGENT,
    PASS_VERSION_BASE,
    request_filed_s,
    request_run_id,
)
from server.workers import registry
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.asyncio
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "team"
GUIDE = "GUIDE-MARK This namespace holds how the team deploys."
REVISION = 3
PRICED = "gpt-4o-mini"
# The eight prerequisites of a request, in the order of `codes.SETUP`.
NEEDED = [p.code for p in codes.SETUP if p.needed_for in ("pass", "opinions")]
# The field every refusal of the error class carries, empty where no hash is compared.
NO_HASH = {"current_sha256": ""}


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _sha(n: int) -> str:
    return f"{n:064x}"


def _proposal(n: int, **more: Any) -> dict[str, Any]:
    """A pending proposal of the namespace, as the chosen-rows statement reads it, with
    the `text` the texts statement would cut for it."""
    return {
        "id": _id(n),
        "memory_key": f"deploy/fact-{n}",
        "version": 1,
        "content_sha256": _sha(n),
        "high": False,
        "scoped": False,
        "text": f"PROPOSAL-MARK-{n} the fact",
        **more,
    }


def _request_row(
    age_s: int, status: str = "active", taken_ago_s: int | None = None, **stored: Any
) -> dict[str, Any]:
    """The row of a request filed `age_s` seconds ago, as `request_rows` reads it; with
    `taken_ago_s`, one a worker took that many seconds ago."""
    now = int(time.time())
    filed = now - age_s
    if taken_ago_s is not None:
        stored["taken_s"] = now - taken_ago_s
    held = {**codes.request_open_metadata([(_id(9), "0" * 16)]), **stored}
    return {
        "org": ORG,
        "namespace": NS,
        "agent": PASS_AGENT,
        "run_id": request_run_id(filed),
        "status": status,
        "metadata": json.dumps(held),
        "version": PASS_VERSION_BASE + 1,
    }


class _World:
    """What the handler reads, and every write it made."""

    def __init__(self) -> None:
        # The codes of the prerequisites that are not met, and of those whose read raises.
        self.unmet: set[str] = set()
        self.unread: set[str] = set()
        self.mode = "assist"
        self.guide: str | None = GUIDE
        self.proposals: list[dict[str, Any]] = []
        # The namespace's request rows, newest first.
        self.requests: list[dict[str, Any]] = []
        # The metadata of the rows the lookback holds.
        self.lookback: list[dict[str, Any]] = []
        self.lease_busy = False
        # What was bound and written.
        self.bound: list[list[str]] = []
        self.leases: list[tuple[str, float]] = []
        self.rows: list[tuple[str, str, int, dict[str, Any]]] = []
        self.audits: list[dict[str, Any]] = []

    def writes(self) -> tuple[int, int, int]:
        return len(self.leases), len(self.rows), len(self.audits)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    def gate(code: str) -> Any:
        async def read(org: str, namespace: str) -> object:
            assert (org, namespace) == (ORG, NS)
            if code in w.unread:
                raise RuntimeError("the store did not answer")
            if code == "guide":
                return await guide(org, namespace)
            return code not in w.unmet

        return read

    async def guide(org: str, namespace: str) -> NamespaceGuideGetOutput | None:
        if w.guide is None:
            return None
        return NamespaceGuideGetOutput(
            namespace=namespace, found=True, content=w.guide, revision=REVISION
        )

    async def pass_mode(org: str, namespace: str, **_: Any) -> str:
        if "mode" in w.unread:
            raise RuntimeError("the store did not answer")
        return w.mode

    async def chosen_rows(org: str, namespace: str, ids: Any, **_: Any) -> list[dict[str, Any]]:
        assert (org, namespace) == (ORG, NS)
        w.bound.append(list(ids))
        return [{k: v for k, v in p.items() if k != "text"} for p in w.proposals if p["id"] in ids]

    async def opinion_texts(org: str, namespace: str, rows: Any, *, chars: int) -> dict[str, str]:
        assert chars == codes.OPINION_TEXT_MAX
        named = {r["id"] for r in rows}
        return {
            p["id"]: p["text"][:chars]
            for p in w.proposals
            if p["id"] in named and p["text"] is not None
        }

    async def request_rows(org: str, namespaces: Any, lower: int, each: int) -> list[Any]:
        assert (org, list(namespaces)) == (ORG, [NS])
        return w.requests[:each]

    async def lookback(org: str, namespace: str) -> list[dict[str, Any]]:
        return w.lookback

    @asynccontextmanager
    async def cluster_lease(name: str, *, ttl_s: float, **options: Any) -> Any:
        assert not options, "the filing waits for no lease"
        if w.lease_busy:
            raise LeaseBusy(name)
        w.leases.append((name, ttl_s))
        yield None

    async def open_request(org: str, namespace: str, filed_s: int, metadata: Any) -> Any:
        w.rows.append((org, namespace, filed_s, metadata))
        row = {**_request_row(0), "run_id": request_run_id(filed_s)}
        w.requests.insert(0, {**row, "metadata": json.dumps(metadata)})
        return row

    async def emit(event_type: str, **row: Any) -> str:
        w.audits.append({"event_type": event_type, **row})
        return "hash"

    monkeypatch.setattr(curator_gates, "GATES", {code: gate(code) for code in NEEDED})
    monkeypatch.setattr(curator_gates, "guide", guide)
    monkeypatch.setattr(store, "pass_mode", pass_mode)
    monkeypatch.setattr(store, "chosen_rows", chosen_rows)
    monkeypatch.setattr(store, "opinion_texts", opinion_texts)
    monkeypatch.setattr(run, "request_rows", request_rows)
    monkeypatch.setattr(curator_opinions, "_lookback", lookback)
    monkeypatch.setattr(requests, "cluster_lease", cluster_lease)
    monkeypatch.setattr(run, "open_request", open_request)
    monkeypatch.setattr(requests.audit, "emit", emit)
    monkeypatch.setattr(requests, "writer_actor", lambda: "user:admin@example.com")
    monkeypatch.setattr(settings, "llm_model", PRICED)
    return w


async def _call(ids: list[str], dry_run: bool = True) -> Any:
    return await requests.handle_curator_opinions_request(
        CuratorOpinionsRequestInput(org=ORG, namespace=NS, memory_ids=ids, dry_run=dry_run)
    )


async def _refused(ids: list[str], dry_run: bool = True) -> PreconditionFailedError:
    with pytest.raises(PreconditionFailedError) as refused:
        await _call(ids, dry_run)
    assert refused.value.status_code == 409
    return refused.value


def _gate_of(code: str) -> dict[str, str]:
    """The detail of the refusal for the prerequisite `code`, as `setup` lists it."""
    entry = next(p for p in codes.SETUP if p.code == code)
    return {"gate": code, "title": entry.title, "changed_by": entry.changed_by, **NO_HASH}


def _passed(out: Any) -> list[tuple[str, str, str, str]]:
    return [(p.memory_id, p.memory_key, p.code, p.title) for p in out.passed_over]


async def test_the_plan_writes_nothing(world: _World) -> None:
    """Fails when a dry run takes the lease, writes a row or emits an audit row."""
    world.proposals = [_proposal(1), _proposal(2)]
    # A filed request first: the world records a write when one is made.
    sent = await _call([_id(1)], dry_run=False)
    assert sent.state == "queued" and world.writes() == (1, 1, 1)
    world.requests.clear()

    plan = await _call([_id(1), _id(2)])
    assert world.writes() == (1, 1, 1)
    assert (plan.dry_run, plan.request_id, plan.state) == (True, "", "")
    assert [(a.memory_id, a.memory_key) for a in plan.asked] == [
        (_id(1), "deploy/fact-1"),
        (_id(2), "deploy/fact-2"),
    ]
    assert plan.passed_over == [] and plan.estimate.calls == 2
    assert plan.starts_within_s == 300


async def test_twenty_one_ids_are_refused() -> None:
    """Fails when a request may name more proposals than one pass asks about."""
    with pytest.raises(ValidationError):
        CuratorOpinionsRequestInput(org=ORG, namespace=NS, memory_ids=[_id(n) for n in range(21)])
    CuratorOpinionsRequestInput(org=ORG, namespace=NS, memory_ids=[_id(n) for n in range(20)])


async def test_no_id_is_refused() -> None:
    """Fails when a request that names nothing is admitted."""
    with pytest.raises(ValidationError):
        CuratorOpinionsRequestInput(org=ORG, namespace=NS, memory_ids=[])


async def test_dry_run_is_the_default() -> None:
    """Fails when a call that does not say so files a request."""
    assert CuratorOpinionsRequestInput(org=ORG, namespace=NS, memory_ids=[_id(1)]).dry_run


@pytest.mark.parametrize("mode", ["findings", "off"])
async def test_a_request_outside_assist_names_the_mode(world: _World, mode: str) -> None:
    """Fails when a namespace that is on in another mode gets a plan, or when the
    refusal does not say which mode a model is asked in."""
    world.mode, world.proposals = mode, [_proposal(1)]
    refused = await _refused([_id(1)])
    assert refused.extra == _gate_of("mode")
    assert f"`{mode}`" in refused.message and "`assist`" in refused.message
    assert "a namespace admin" in refused.message
    assert world.bound == []


async def test_a_request_is_refused_while_the_worker_switch_is_off(world: _World) -> None:
    """Fails when a request is filed on a deployment whose worker never serves it."""
    world.unmet = {"deployment_on"}
    refused = await _refused([_id(1)], dry_run=False)
    assert refused.extra == _gate_of("deployment_on")
    assert "an operator can change it" in refused.message
    assert world.writes() == (0, 0, 0)


async def test_a_request_is_refused_when_the_fleet_is_not_ready(world: _World) -> None:
    """Fails when a request is filed while a replica predates the curator."""
    world.unmet = {"fleet_ready"}
    assert (await _refused([_id(1)])).extra == _gate_of("fleet_ready")


async def test_a_request_is_refused_in_a_restricted_namespace_that_is_not_served(
    world: _World,
) -> None:
    """Fails when a request reads a namespace the deployment's workers may not."""
    world.unmet = {"restricted_serve"}
    assert (await _refused([_id(1)])).extra == _gate_of("restricted_serve")
    assert world.bound == []


async def test_a_request_without_a_provider_a_guide_or_with_model_calls_off_names_the_gate(
    world: _World,
) -> None:
    """Fails when a refusal names another prerequisite than the one that is unmet, or
    says a role that cannot change it."""
    who = {"provider": "an operator", "model_on": "an org admin", "guide": "a namespace admin"}
    for code, role in who.items():
        world.unmet, world.guide = {code}, None if code == "guide" else GUIDE
        refused = await _refused([_id(1)])
        assert refused.extra == _gate_of(code)
        assert refused.message == f"`{refused.extra['title']}` does not hold; {role} can change it"


async def test_a_request_over_the_cap_says_why(world: _World) -> None:
    """Fails when a request is filed although the curator's share of the cap is spent,
    or when the refusal lacks the title or who changes it."""
    world.unmet = {"under_cap"}
    refused = await _refused([_id(1)], dry_run=False)
    assert refused.extra == {
        "gate": "under_cap",
        "title": "The curator's share of the namespace's daily cost cap is unspent",
        "changed_by": "namespace_admin",
        "current_sha256": "",
    }
    assert world.writes() == (0, 0, 0)


async def test_an_unread_gate_refuses(world: _World) -> None:
    """Fails when a prerequisite whose read raises counts as met."""
    for code in ("fleet_ready", "mode", "under_cap", "guide"):
        world.unread = {code}
        assert (await _refused([_id(1)])).extra == _gate_of(code)
    assert world.bound == []


async def test_the_first_unmet_gate_follows_the_setup_order(world: _World) -> None:
    """Fails when the gates are read for other prerequisites than a pass's and its
    opinions', or when the refusal names a later one than the first that is unmet."""
    assert NEEDED == [
        "deployment_on",
        "fleet_ready",
        "mode",
        "restricted_serve",
        "provider",
        "model_on",
        "under_cap",
        "guide",
    ]
    world.unmet = set(NEEDED)
    world.mode, world.guide = "findings", None
    for at, code in enumerate(NEEDED):
        first = await curator_gates.first_unmet(ORG, NS)
        assert first is not None and first.code == code, (code, first)
        world.unmet.discard(code)
        if code == "mode":
            world.mode = "assist"
        assert len(world.unmet) == len(NEEDED) - at - 1
    assert await curator_gates.first_unmet(ORG, NS) is not None
    world.guide = GUIDE
    assert await curator_gates.first_unmet(ORG, NS) is None


async def test_an_unpriced_model_reads_unknown_not_zero(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the cost of a model the price table does not hold reads as 0."""
    monkeypatch.setattr(settings, "llm_model", "scripted-unlisted-1")
    world.proposals = [_proposal(1)]
    plan = await _call([_id(1)])
    assert (plan.estimate.calls, plan.estimate.usd, plan.estimate.priced) == (1, None, False)
    # Nothing to ask costs nothing, whatever the model.
    nothing = await _call([_id(7)])
    assert (nothing.estimate.calls, nothing.estimate.usd) == (0, 0.0)


async def test_the_estimate_counts_the_prompts_the_worker_would_send(world: _World) -> None:
    """Fails when the estimate differs from the price of the system text, the fenced
    guide and the cut proposal at four characters a token plus the output limit."""
    long = "x" * (codes.OPINION_TEXT_MAX + 500)
    world.proposals = [_proposal(1), _proposal(2, text=long)]
    plan = await _call([_id(1), _id(2)])

    def cost(text: str) -> float:
        user = prompts.opinion_user(GUIDE, text, new_nonce(GUIDE, text))
        tokens = math.ceil((len(prompts.OPINION_SYSTEM) + len(user)) / 4)
        return cost_accumulator.llm_cost_usd(PRICED, tokens, llm_max_tokens("curator_advice"))

    expected = cost("PROPOSAL-MARK-1 the fact") + cost(long[: codes.OPINION_TEXT_MAX])
    assert expected > 0
    assert plan.estimate.usd == round(expected, 6)
    assert (plan.estimate.calls, plan.estimate.priced) == (2, True)


async def test_an_id_of_another_namespace_reads_not_pending(world: _World) -> None:
    """Fails when an id the namespace does not hold as a pending proposal answers a key
    or another code than a missing id."""
    world.proposals = [_proposal(1)]
    plan = await _call([_id(1), _id(50)])
    assert [a.memory_id for a in plan.asked] == [_id(1)]
    assert _passed(plan) == [
        (_id(50), "", "not_pending", "Not a pending proposal of this namespace")
    ]
    # A proposal rewritten or decided after its row was read has no text: the same.
    world.proposals = [_proposal(2, text=None)]
    assert _passed(await _call([_id(2)])) == [
        (_id(2), "", "not_pending", "Not a pending proposal of this namespace")
    ]


async def test_a_pending_proposal_with_an_empty_value_is_passed_over_by_name(
    world: _World,
) -> None:
    """Fails when a pending proposal whose value is empty is asked about, which the
    worker would never answer, or reads as an id the namespace does not hold."""
    world.proposals = [_proposal(1, text=""), _proposal(2)]
    plan = await _call([_id(1), _id(2)])
    assert _passed(plan) == [(_id(1), "deploy/fact-1", "no_text", "Holds no text to ask about")]
    assert [a.memory_id for a in plan.asked] == [_id(2)]
    assert plan.estimate.calls == 1


async def test_a_malformed_id_reads_not_pending_and_is_not_bound(world: _World) -> None:
    """Fails when an id that is no UUID reaches the statement, where it would fail the
    whole call, or reads other than a missing id."""
    world.proposals = [_proposal(1)]
    odd = ["not-an-id", _id(1).upper().replace("0", "A"), "{" + _id(1) + "}", ""]
    plan = await _call([*odd, _id(1)])
    assert world.bound == [[_id(1)]]
    assert _passed(plan) == [
        (raw, "", "not_pending", "Not a pending proposal of this namespace") for raw in odd
    ]
    assert [a.memory_id for a in plan.asked] == [_id(1)]


async def test_a_proposal_filed_under_a_user_or_marked_high_is_passed_over(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a proposal of a user's or a session's scope, or one marked `high`, is
    asked about, or when a row marked `high` has its text read."""
    secret = "the launch code"
    world.proposals = [
        _proposal(1, scoped=True),
        _proposal(2, high=True, text=secret),
        _proposal(3, high=True, scoped=True),
        _proposal(4),
    ]
    read: list[str] = []
    cut = store.opinion_texts

    async def texts(org: str, namespace: str, rows: Any, *, chars: int) -> dict[str, str]:
        read.extend(r["id"] for r in rows)
        return await cut(org, namespace, rows, chars=chars)

    monkeypatch.setattr(store, "opinion_texts", texts)
    plan = await _call([_id(n) for n in (1, 2, 3, 4)])
    assert _passed(plan) == [
        (_id(1), "deploy/fact-1", "scoped", "Filed under a user or a session"),
        (_id(2), "deploy/fact-2", "sensitive", "Marked or read as sensitive"),
        (_id(3), "deploy/fact-3", "sensitive", "Marked or read as sensitive"),
    ]
    assert [a.memory_id for a in plan.asked] == [_id(4)] and read == [_id(4)]
    assert plan.estimate.calls == 1


async def test_a_text_that_reads_as_sensitive_is_passed_over(world: _World) -> None:
    """Fails when a proposal whose row is unmarked and whose text reads as `high` is
    asked about: the worker would pass it over, and the estimate would count it."""
    world.proposals = [_proposal(1, text="password: hunter2-correct-horse"), _proposal(2)]
    assert requests.reads_high(world.proposals[0]["text"])
    plan = await _call([_id(1), _id(2)])
    assert _passed(plan) == [(_id(1), "deploy/fact-1", "sensitive", "Marked or read as sensitive")]
    assert [a.memory_id for a in plan.asked] == [_id(2)]


async def test_a_proposal_with_an_opinion_on_this_text_and_guide_is_passed_over(
    world: _World,
) -> None:
    """Fails when a proposal with a stored opinion on its content at the guide's
    revision is asked about again, or when an opinion on other text or an earlier
    revision keeps it from being asked."""

    def opinion(n: int, sha: str, revision: int) -> dict[str, Any]:
        return {
            "memory_id": _id(n),
            "hash_prefix": curator_opinions.hash_prefix(sha),
            "verdict": "fits",
            "reason": "in_scope",
            "guide_revision": revision,
        }

    world.proposals = [_proposal(1), _proposal(2), _proposal(3)]
    world.lookback = [
        {
            "prompt_version": 1,
            "opinions": [
                opinion(1, _sha(1), REVISION),
                opinion(2, _sha(99), REVISION),
                opinion(3, _sha(3), REVISION - 1),
            ],
        }
    ]
    plan = await _call([_id(1), _id(2), _id(3)])
    assert _passed(plan) == [
        (_id(1), "deploy/fact-1", "has_opinion", "Has an opinion on this text and guide")
    ]
    assert [a.memory_id for a in plan.asked] == [_id(2), _id(3)]


async def test_an_id_sent_twice_is_asked_once(world: _World) -> None:
    """Fails when a repeated id is bound, asked about or passed over twice."""
    world.proposals = [_proposal(1), _proposal(2)]
    plan = await _call([_id(2), _id(1), _id(2), _id(8), _id(8)])
    assert [a.memory_id for a in plan.asked] == [_id(2), _id(1)]
    assert [p.memory_id for p in plan.passed_over] == [_id(8)]
    assert world.bound == [[_id(2), _id(1), _id(8)]]
    assert plan.estimate.calls == 2


@pytest.mark.parametrize(("state", "taken_ago_s"), [("queued", None), ("running", 5)])
async def test_a_second_request_is_refused_while_one_is_open(
    world: _World, state: str, taken_ago_s: int | None
) -> None:
    """Fails when a namespace with a queued or a running request gets a plan or a
    second row, or when the refusal does not name the open request."""
    row = _request_row(10, taken_ago_s=taken_ago_s)
    world.proposals, world.requests = [_proposal(1)], [row]
    for dry_run in (True, False):
        refused = await _refused([_id(1)], dry_run)
        assert refused.extra == {"request_id": row["run_id"], "state": state, **NO_HASH}
    assert world.writes() == (0, 0, 0) and world.bound == []


async def test_a_request_filed_while_the_plan_was_read_is_refused_under_the_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the filing does not read the newest request and the mode again under
    the lease: two filings at once would each write a row."""
    world.proposals = [_proposal(1)]
    other = _request_row(0)
    texts = store.opinion_texts

    async def filed_meanwhile(*a: Any, **kw: Any) -> dict[str, str]:
        world.requests.insert(0, other)
        return await texts(*a, **kw)

    monkeypatch.setattr(store, "opinion_texts", filed_meanwhile)
    refused = await _refused([_id(1)], dry_run=False)
    assert refused.extra == {"request_id": other["run_id"], "state": "queued", **NO_HASH}
    assert world.writes() == (1, 0, 0)

    world.requests.clear()

    async def mode_set_meanwhile(*a: Any, **kw: Any) -> dict[str, str]:
        world.mode = "findings"
        return await texts(*a, **kw)

    monkeypatch.setattr(store, "opinion_texts", mode_set_meanwhile)
    refused = await _refused([_id(1)], dry_run=False)
    assert refused.extra == _gate_of("mode") and "`findings`" in refused.message
    assert world.writes() == (2, 0, 0)


@pytest.mark.parametrize(
    "stored",
    [
        {"age_s": codes.REQUEST_QUEUED_SECONDS + 1},
        {"age_s": 900, "taken_ago_s": codes.PASS_ABANDONED_SECONDS + 1},
        {"age_s": 5, "status": "completed", "outcome": "done"},
        {"age_s": 5, "status": "completed", "outcome": "mode_changed"},
    ],
    ids=["expired", "abandoned", "done", "mode_changed"],
)
async def test_an_expired_request_does_not_block_the_next(
    world: _World, stored: dict[str, Any]
) -> None:
    """Fails when a request no worker took in time, one its worker left, or a closed
    one keeps the namespace from asking again, or when the handler closes a row."""
    row = _request_row(**stored)
    world.proposals, world.requests = [_proposal(1)], [row]
    sent = await _call([_id(1)], dry_run=False)
    assert sent.state == "queued"
    ((_, _, filed_s, _),) = world.rows
    # A second later than the newest request's at the least, so no id is written twice.
    assert filed_s > request_filed_s(row["run_id"])
    assert sent.request_id == request_run_id(filed_s) != row["run_id"]


async def test_a_request_in_the_second_of_the_newest_takes_the_next_second(
    world: _World,
) -> None:
    """Fails when a request filed in the second a closed one names writes onto its row."""
    ahead = _request_row(-3, status="completed", outcome="done")
    world.proposals, world.requests = [_proposal(1)], [ahead]
    sent = await _call([_id(1)], dry_run=False)
    assert request_filed_s(sent.request_id) == request_filed_s(ahead["run_id"]) + 1


async def test_every_id_passed_over_writes_no_row(world: _World) -> None:
    """Fails when a request that would ask about nothing takes the lease, writes a row
    or leaves an audit row."""
    world.proposals = [_proposal(1, high=True)]
    sent = await _call([_id(1), _id(2)], dry_run=False)
    assert (sent.state, sent.request_id, sent.dry_run) == ("nothing_to_ask", "", False)
    assert [p.code for p in sent.passed_over] == ["sensitive", "not_pending"]
    assert (sent.estimate.calls, sent.estimate.usd) == (0, 0.0)
    assert world.writes() == (0, 0, 0)


async def test_a_busy_lease_answers_503_with_a_retry_hint(world: _World) -> None:
    """Fails when a filing waits for a pass that holds the namespace's lease, writes
    without the lease, or answers a refusal a client would not retry."""
    world.proposals, world.lease_busy = [_proposal(1)], True
    with pytest.raises(OverloadedError) as busy:
        await _call([_id(1)], dry_run=False)
    assert (busy.value.status_code, busy.value.extra["retry_after_s"]) == (503, 5)
    assert world.writes() == (0, 0, 0)
    # The plan takes no lease, so a pass that holds it does not keep a plan back.
    assert (await _call([_id(1)])).estimate.calls == 1


async def test_the_plan_writes_no_audit_row_and_an_applied_request_writes_one(
    world: _World,
) -> None:
    """Fails when a plan is audited, when a filed request is not, or when the audit
    row or the request row holds more than ids, hash prefixes and counts."""
    world.proposals = [_proposal(1), _proposal(2), _proposal(3, scoped=True)]
    ids = [_id(1), _id(2), _id(3)]
    plan = await _call(ids)
    assert world.audits == []

    sent = await _call(ids, dry_run=False)
    assert (sent.asked, sent.passed_over, sent.estimate) == (
        plan.asked,
        plan.passed_over,
        plan.estimate,
    )
    assert world.leases == [(f"curator:{ORG}:{NS}", 30)]
    ((org, namespace, filed_s, metadata),) = world.rows
    assert (org, namespace, sent.request_id) == (ORG, NS, request_run_id(filed_s))
    assert metadata == codes.request_open_metadata(
        [(_id(n), curator_opinions.hash_prefix(_sha(n))) for n in (1, 2)]
    )
    assert world.audits == [
        {
            "event_type": "curator.opinions_request",
            "org": ORG,
            "namespace": NS,
            "actor": "user:admin@example.com",
            "subject": {
                "request_id": sent.request_id,
                "asked": 2,
                "passed_over": 1,
                "estimate_calls": 2,
                "estimate_usd": plan.estimate.usd,
                "priced": True,
            },
        }
    ]
    stored = json.dumps([world.audits, metadata])
    assert "deploy/fact" not in stored and "PROPOSAL-MARK" not in stored
    assert not any(_id(n) in json.dumps(world.audits) for n in (1, 2, 3))


async def test_the_wait_is_the_workers_tick(world: _World) -> None:
    """Fails when the wait a caller is told differs from the curator's interval in the
    worker registry."""
    (tick,) = [w.cadence_seconds() for w in registry._WORKERS if w.name == "curator"]
    assert tick == codes.REQUEST_STARTS_WITHIN_SECONDS
    world.proposals = [_proposal(1)]
    assert (await _call([_id(1)])).starts_within_s == tick


async def test_the_status_reads_the_request_the_filing_reads(world: _World) -> None:
    """Fails when the filing derives a request's state by another rule than
    `curator.status` serves."""
    world.requests = [_request_row(10)]
    served = await curator_status.newest_request(ORG, NS)
    assert served is not None
    refused = await _refused([_id(1)])
    assert refused.extra == {"request_id": served.request_id, "state": served.state, **NO_HASH}


async def test_the_plan_waits_for_the_authority_and_refuses_when_it_is_down(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, under the Postgres memory authority, the plan reads ClickHouse before
    the authority's barrier answered: it would pass over a proposal committed a moment
    ago as not pending."""

    async def down(*_: Any, **__: Any) -> Any:
        raise pg.PostgresUnavailableError("down")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "barrier", down)
    world.proposals = [_proposal(1)]
    with pytest.raises(pg.PostgresUnavailableError) as raised:
        await _call([_id(1)])
    assert raised.value.status_code == 503
    assert world.bound == [] and world.writes() == (0, 0, 0)


def _memory(n: int, **kw: Any) -> str:
    """One version of a `loom.memory` row: a pending proposal of the namespace's shared
    scope unless said otherwise."""
    cols = {
        "org": f"'{ORG}'",
        "namespace": f"'{kw.get('ns', NS)}'",
        "agent": "'writer'",
        "user_id": f"'{kw.get('user_id', '-')}'",
        "session_id": f"'{kw.get('session_id', '-')}'",
        "memory_key": f"'deploy/fact-{n}'",
        "memory_type": "'semantic'",
        "value": f"'\"VALUE-MARK-{n}\"'",
        "sensitivity": f"'{kw.get('sensitivity', '')}'",
        "version": str(kw.get("version", 1)),
        "status": f"'{kw.get('status', 'proposed')}'",
        "memory_id": f"'{_id(n)}'",
        "content_sha256": f"'{_sha(n)}'",
        "tombstoned_at": "now()" if kw.get("deleted") else "NULL",
    }
    return f"INSERT INTO loom.memory ({', '.join(cols)}) VALUES ({', '.join(cols.values())})"


@needs_clickhouse
async def test_the_statement_reads_the_chosen_pending_rows_with_their_mark_and_scope() -> None:
    """Fails when the chosen-rows statement returns a row of another namespace, a
    decided or a deleted one or one that was not named, drops a row for its mark or its
    scope, misreads either flag, or names the value column."""
    assert "value" not in store._CHOSEN_ROWS_SQL
    ch = LocalCH(
        ddl("memory"),
        "SYSTEM STOP MERGES loom.memory",
        _memory(1),
        _memory(2, sensitivity="high"),
        _memory(3, user_id="ada"),
        _memory(4, session_id="s-1"),
        _memory(5, status="active"),
        _memory(6),
        _memory(6, version=2, deleted=True),
        _memory(7, ns="other"),
        _memory(8),
    )
    rows = await store.chosen_rows(ORG, NS, [_id(n) for n in range(1, 8)], ch=ch)
    marks = ((1, False, False), (2, True, False), (3, False, True), (4, False, True))
    assert sorted(rows, key=lambda r: r["id"]) == [
        {
            "id": _id(n),
            "memory_key": f"deploy/fact-{n}",
            "version": 1,
            "content_sha256": _sha(n),
            "high": high,
            "scoped": scoped,
        }
        for n, high, scoped in marks
    ]
    assert await store.chosen_rows(ORG, NS, [], ch=ch) == []
