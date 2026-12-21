"""The suggestion pass end to end: a coding capture's job, one pass of the worker with a
scripted model, then `memory.suggestions` and `memory.suggestion_decide` over HTTP.

The capture's job is written in this process as the capture pipeline writes it, and the
pass runs here too, reading only this test's org; the rows are written, listed and decided
on the server, against the same ClickHouse. A rejected pair is not suggested again by a
later capture, a held row's suggestions go when the row is rejected in review, a namespace
switched off writes no job, the pass's own spend stops it at its share of the namespace's
cap and the worklist says so, and one accept of a journey's suggestions refutes the
hypothesis and notes the decision resting on it. The prompt holds only rows every reader
of its new rows can read.

Needs LOOM_BASE_URL and the server's ClickHouse (LOOM_CH_HOST)."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from server.core.datetimes import naive_utc_now_ms
from server.llm.client import LLMResult
from server.memory.api.models_suggestions import MemorySuggestionsInput
from server.memory.app import link_suggestions as suggestions
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import link_suggestions as domain
from server.memory.store import link_suggestions as store
from server.memory.store import operator_edges
from server.memory.store.rows import MemoryRow
from server.settings import settings
from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration._suggestions import pending, read_back

pytestmark = pytest.mark.asyncio

AGENT = "claude-code"
ACCEPTOR = "ana@example.test"
# A coding capture's tags: the plugin's source and who spoke.
CAPTURE_TAGS = ("source:claude-code", "source_role:user")
_LABEL = re.compile(r"^\[([NS]\d+)\]")


class _Prompt:
    """The user turn the model was sent: the label each row's text is shown under."""

    def __init__(self, text: str) -> None:
        self.text = text

    def __call__(self, snippet: str) -> str:
        label = ""
        for line in self.text.splitlines():
            if m := _LABEL.match(line):
                label = m.group(1)
            elif snippet in line:
                assert label, snippet
                return label
        raise AssertionError(f"{snippet!r} is not in the prompt")


class _Model:
    """The suggestion model: each call answers what `answer` builds from the prompt."""

    provider, model = "openai", "gpt-6.1-sol"

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.answer: Callable[[_Prompt], dict[str, Any]] = lambda _p: {"kinds": [], "links": []}
        # USD each call bills, as a provider's reply would.
        self.charge = 0.0

    async def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResult:
        self.prompts.append(user)
        if self.charge:
            from server.observability import cost_accumulator

            cost_accumulator.report_charge(self.model, self.charge)
        text = json.dumps(self.answer(_Prompt(user)))
        return LLMResult(
            text=text,
            tokens_in=200,
            tokens_out=60,
            provider=self.provider,
            model=self.model,
            stop_reason="stop",
        )


def _link(p: _Prompt, a: str, b: str, relation: str, quote: str) -> dict[str, str]:
    return {
        "from": p(a),
        "to": p(b),
        "relation": relation,
        "quote": quote,
        "reason": f"The new row's words bear on the other row ({relation}).",
    }


def _kind(p: _Prompt, text: str, kind: str, status: str = "") -> dict[str, str]:
    return {"row": p(text), "kind": kind, "status": status, "reason": f"It reads as a {kind}."}


class _OnlyOrg:
    """The job queue reads, limited to this test's org."""

    def __init__(self, ch: Any, org: str) -> None:
        self.ch, self.org = ch, org

    async def query_all(self, sql: str, params: Any = None) -> Any:
        sql = sql.replace("WHERE ", "WHERE org = {only_org:String} AND ", 1)
        return await self.ch.query_all(sql, params={**(params or {}), "only_org": self.org})


class _Ns:
    """One namespace of a fresh org: an admin who writes the rows, and a person who decides
    the suggestions on them."""

    def __init__(self, c: httpx.AsyncClient, org: str, namespace: str, tokens: dict[str, str]):
        self.c, self.org, self.namespace, self.tokens = c, org, namespace, tokens

    async def call(self, op: str, *, who: str = "admin", **body: Any) -> dict[str, Any]:
        sent = {"org": self.org, "namespace": self.namespace, **body}
        token = self.tokens[who]
        r = await past_rate_limit(
            lambda: self.c.post(
                f"/v1/{op}", json=sent, headers={"Authorization": f"Bearer {token}"}
            )
        )
        assert r.status_code == 200, (op, r.status_code, r.text[:500])
        out: dict[str, Any] = r.json()
        return out

    async def set(self, key: str, value: str, **kw: Any) -> dict[str, Any]:
        return await self.call("memory.set", agent=AGENT, memory_key=key, value=value, **kw)

    async def rows(self, *keys: str) -> dict[str, MemoryRow]:
        """The live row at each key, read back once every one is there."""
        found: dict[str, MemoryRow] = {}

        async def all_read() -> bool:
            async with _in_process.stores():
                found.update(await read_back(self.org, self.namespace, list(keys)))
            return set(found) >= set(keys)

        await eventually(all_read, max_wait=15.0, description=f"{keys} read back")
        return found

    async def capture(self, *rows: MemoryRow, user_id: str = "-") -> dict[str, Any]:
        """A coding capture that wrote `rows` writes its job, then one pass runs; the pass's
        counts."""
        state = WorkflowState(
            org=self.org,
            namespace=self.namespace,
            agent=AGENT,
            user_id=user_id,
            session_id=f"sess-{uuid.uuid4().hex[:8]}",
            extra_tags=list(CAPTURE_TAGS),
        )
        state.written = [{"memory_key": r.memory_key, "memory_id": r.memory_id} for r in rows]
        from server.memory.workers.link_suggestions import run_pass

        async with _in_process.stores():
            await suggestions.enqueue_after_capture(state)
            return await run_pass()

    async def listed(self) -> dict[str, dict[str, Any]]:
        """The pending suggestions `memory.suggestions` lists, by id."""
        out = await self.call("memory.suggestions", who="person")
        return {s["id"]: s for s in out["suggestions"]}

    async def decide(self, decision: str, *listed: dict[str, Any]) -> list[dict[str, Any]]:
        """`listed` decided as the person, with the hash each listing served."""
        out = await self.call(
            "memory.suggestion_decide",
            who="person",
            ids=[s["id"] for s in listed],
            decision=decision,
            approved_sha256={s["id"]: s["content_sha256"] for s in listed},
        )
        results: list[dict[str, Any]] = out["results"]
        return results

    async def stored(self, fingerprint: str) -> dict[str, Any]:
        async with _in_process.stores():
            got = await store.by_fingerprints(self.org, self.namespace, [fingerprint])
        return got[fingerprint]

    async def edges(self, from_key: str, relation: str) -> list[dict[str, Any]]:
        async with _in_process.stores():
            rows = await operator_edges.edge_rows_out(
                self.org, self.namespace, [from_key], relations=[relation]
            )
        return [e for e in rows if e["tombstoned_at"] is None]

    async def kind(self, key: str) -> tuple[str, str, str]:
        got = await self.call("memory.get", agent=AGENT, memory_key=key)
        state = got.get("kind_state") or {}
        return got["memory_type"], state.get("status", ""), state.get("status_by", "")

    def link_id(self, from_key: str, relation: str, to_key: str) -> str:
        return domain.wire_id(
            domain.fingerprint_link(self.org, self.namespace, from_key, relation, to_key)
        )

    def kind_id(self, key: str, kind: str) -> str:
        return domain.wire_id(domain.fingerprint_kind(self.org, self.namespace, key, kind))


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> _Model:
    """The scripted suggestion model, the pass on, and the job queue read for this test's
    org alone."""
    scripted = _Model()
    monkeypatch.setattr(suggestions, "_client", lambda: scripted)
    monkeypatch.setattr(settings, "memory_link_suggestions_enabled", True)
    # This process serves no traffic, so it reads no replica heartbeats; the server it
    # tests runs this build.
    monkeypatch.setattr(suggestions, "every_live_replica_at", lambda migration: True)
    return scripted


@pytest.fixture
async def ns(
    control_plane_url: str, mint_test_token: Any, model: _Model, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Ns]:
    org, namespace = unique_org("suggest"), f"suggest-{uuid.uuid4().hex[:8]}"
    tokens = {
        "admin": mint_test_token(
            org=org,
            namespaces=[namespace],
            roles=["admin"],
            subject="ops",
            is_service_account=False,
        ),
        "person": mint_test_token(
            org=org,
            namespaces=[namespace],
            roles=["writer"],
            subject=ACCEPTOR,
            is_service_account=False,
        ),
    }
    for name in ("due_jobs", "stale_jobs"):
        read = getattr(store, name)

        async def only(*, read: Any = read, **kw: Any) -> Any:
            from server.core.ch import get_client

            return await read(**kw, ch=_OnlyOrg(get_client(), org))

        monkeypatch.setattr(store, name, only)
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        yield _Ns(c, org, namespace, tokens)


HYP_CLAIM = "Warming the cache at deploy keeps the p99 latency under 50 ms"
RUN_TEXT = "Replayed the deploy trace with a warm cache: the p99 latency was 48 ms"


async def test_capture_then_pass_then_list(ns: _Ns, model: _Model) -> None:
    await ns.call(
        "hypothesis.record", agent=AGENT, memory_key="hyp:cache", name="cache", claim=HYP_CLAIM
    )
    await ns.set("bench/run", RUN_TEXT)
    rows = await ns.rows("bench/run", "hyp:cache")
    model.answer = lambda p: {
        "kinds": [_kind(p, RUN_TEXT, "experiment", "done")],
        "links": [_link(p, RUN_TEXT, HYP_CLAIM, "supports", "the p99 latency was 48 ms")],
    }
    out = await ns.capture(rows["bench/run"])
    assert (out["done"], out["suggested"], out["failed"]) == (1, 2, 0), out
    # The new row and the stored hypothesis nearest it were both in the prompt.
    (prompt,) = model.prompts
    assert RUN_TEXT in prompt and HYP_CLAIM in prompt
    listed = await ns.listed()
    link, kind = (
        ns.link_id("bench/run", "supports", "hyp:cache"),
        ns.kind_id("bench/run", "experiment"),
    )
    assert set(listed) == {link, kind}
    assert listed[link]["quote"] == "the p99 latency was 48 ms"
    assert listed[kind]["suggested_kind"] == "experiment"
    async with _in_process.stores() as ch:
        job = await ch.query_one(
            "SELECT state, suggested, model, attempts FROM loom.memory_suggestion_jobs FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            params={"org": ns.org, "ns": ns.namespace},
        )
    assert (job["state"], job["suggested"], job["attempts"]) == ("done", 2, 1)
    assert job["model"] == model.model


async def test_rejection_memory_across_a_second_capture(ns: _Ns, model: _Model) -> None:
    await ns.call(
        "hypothesis.record", agent=AGENT, memory_key="hyp:cache", name="cache", claim=HYP_CLAIM
    )
    await ns.set("bench/run", RUN_TEXT)
    rows = await ns.rows("bench/run", "hyp:cache")
    model.answer = lambda p: {
        "links": [_link(p, RUN_TEXT, HYP_CLAIM, "supports", "the p99 latency was 48 ms")]
    }
    assert (await ns.capture(rows["bench/run"]))["suggested"] == 1
    (s,) = (await ns.listed()).values()
    out = await ns.call(
        "memory.suggestion_decide", who="person", ids=[s["id"]], decision="reject", note="no"
    )
    assert [r["state"] for r in out["results"]] == ["rejected"]
    # A later capture of the same row: the model proposes the pair again, and it is left out.
    again = await ns.capture(rows["bench/run"])
    assert (again["done"], again["suggested"]) == (1, 0), again
    assert len(model.prompts) == 2
    assert await ns.listed() == {}
    fp = domain.fingerprint_link(ns.org, ns.namespace, "bench/run", "supports", "hyp:cache")
    assert (await ns.stored(fp))["state"] == "rejected"


async def test_held_row_suggestions_drop_on_reject(
    ns: _Ns, model: _Model, mint_test_token: Any
) -> None:
    ns.tokens["proposer"] = mint_test_token(
        org=ns.org, namespaces=[ns.namespace], roles=["writer"], subject="capture-bot"
    )
    await ns.call(
        "hypothesis.record", agent=AGENT, memory_key="hyp:cache", name="cache", claim=HYP_CLAIM
    )
    wrote = await ns.call(
        "memory.set",
        who="proposer",
        agent=AGENT,
        memory_key="bench/run",
        value=RUN_TEXT,
        proposed=True,
    )
    assert wrote["status"] == "proposed", wrote
    await ns.rows("hyp:cache")
    async with _in_process.stores():
        from server.memory.store.reads import heads_by_ids

        held = (await heads_by_ids(ns.org, ns.namespace, [wrote["memory_id"]]))[wrote["memory_id"]]
    model.answer = lambda p: {
        "links": [_link(p, RUN_TEXT, HYP_CLAIM, "supports", "the p99 latency was 48 ms")]
    }
    assert (await ns.capture(held))["suggested"] == 1
    fp = domain.fingerprint_link(ns.org, ns.namespace, "bench/run", "supports", "hyp:cache")
    made = await ns.stored(fp)
    assert (made["state"], made["held"], made["memory_id"]) == ("pending", 1, held.memory_id)
    (proposal,) = (await ns.call("memory.proposals"))["proposals"]
    decided = await ns.call(
        "memory.proposal_decide",
        memory_keys=["bench/run"],
        decision="reject",
        approved_sha256={"bench/run": proposal["content_sha256"]},
    )
    assert [r["decided"] for r in decided["results"]] == [True], decided
    dropped = await ns.stored(fp)
    assert (dropped["state"], dropped["decision_code"]) == ("dropped", "row_rejected")


async def test_switch_off_writes_no_job(ns: _Ns, model: _Model) -> None:
    await ns.call("namespace.register", owner_email="ops@example.test", link_suggestions=False)
    await ns.set("bench/run", RUN_TEXT)
    rows = await ns.rows("bench/run")
    out = await ns.capture(rows["bench/run"])
    assert (out["done"], out["skipped"], out["suggested"]) == (0, 0, 0), out
    assert model.prompts == []
    from server.memory.app import drops

    params = {"org": ns.org, "ns": ns.namespace, "stage": domain.DROP_STAGE}
    counted: dict[str, int] = {}

    async def ledger_counts() -> bool:
        # The ledger's rows go in as an async insert: read until they land.
        async with _in_process.stores() as ch:
            await drops.flush_drops()
            rows = await ch.query_all(
                f"SELECT reason, sum(n) AS n FROM {drops.TABLE}"
                " WHERE org = {org:String} AND namespace = {ns:String} AND stage = {stage:String}"
                " GROUP BY reason",
                params=params,
            )
        counted.update({r["reason"]: int(r["n"]) for r in rows})
        return bool(counted)

    await eventually(ledger_counts, max_wait=15.0, description="the drop counted")
    assert counted == {"switched_off": 1}
    async with _in_process.stores() as ch:
        jobs = await ch.query_one(
            "SELECT count() AS n FROM loom.memory_suggestion_jobs"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            params=params,
        )
    assert int(jobs["n"]) == 0


async def test_cost_cap_pauses_and_worklist_says_so(ns: _Ns, model: _Model) -> None:
    """The pass's own spend, billed as `worker.link_suggestions`, reaches its share of the
    namespace's cap: the next capture's job ends skipped `capped` with no call, a page and
    a count of `memory.suggestions` say `cost_cap`, and so does the worklist's
    `link_suggestion` kind, which still lists the suggestion the first pass made. Fails
    when the cost events and the cap read name the pass's spend apart. The answers are read
    in this process, where the scripted model stands in for the pinned one: the server
    under test has no key for it."""
    from server.identity.api.models_worklist import NamespaceWorklistInput
    from server.identity.app.namespace_worklist import handle_namespace_worklist
    from server.memory.app.suggestions_ops import handle_memory_suggestions

    await ns.call("namespace.register", owner_email="ops@example.test", daily_cost_cap_usd=0.40)
    await ns.call(
        "hypothesis.record", agent=AGENT, memory_key="hyp:cache", name="cache", claim=HYP_CLAIM
    )
    await ns.set("bench/run", RUN_TEXT)
    rows = await ns.rows("bench/run", "hyp:cache")
    model.answer = lambda p: {
        "links": [_link(p, RUN_TEXT, HYP_CLAIM, "supports", "the p99 latency was 48 ms")]
    }
    # Past the pass's share of the cap, 0.25 of 0.40, and short of the whole cap.
    model.charge = 0.20
    first = await ns.capture(rows["bench/run"])
    assert (first["done"], first["skipped"]) == (1, 0), first
    second = await ns.capture(rows["bench/run"])
    assert (second["done"], second["skipped"]) == (0, 1), second
    assert len(model.prompts) == 1
    asked = {"org": ns.org, "namespace": ns.namespace}
    async with _in_process.stores() as ch:
        jobs = await ch.query_all(
            "SELECT state, skip_reason FROM loom.memory_suggestion_jobs FINAL"
            " WHERE org = {org:String} AND namespace = {namespace:String}",
            params=asked,
        )
        page = await handle_memory_suggestions(MemorySuggestionsInput(**asked))
        count = await handle_memory_suggestions(MemorySuggestionsInput(**asked, count_only=True))
        worklist = await handle_namespace_worklist(
            NamespaceWorklistInput(**asked, kinds=["link_suggestion"])
        )
    assert sorted((j["state"], j["skip_reason"]) for j in jobs) == [
        ("done", ""),
        ("skipped", "capped"),
    ]
    assert (page.paused_reason, count.paused_reason) == ("cost_cap", "cost_cap")
    (kind,) = [k for k in worklist.kinds if k.kind == "link_suggestion"]
    assert (kind.total, kind.paused_reason) == (1, "cost_cap")
    assert [k.kind for k in worklist.kinds if k.paused_reason is not None] == ["link_suggestion"]
    assert [(e.ref, e.target_key, e.label, e.state) for e in worklist.entries] == [
        (
            ns.link_id("bench/run", "supports", "hyp:cache"),
            "bench/run",
            "supports hyp:cache",
            "pending",
        )
    ]


DECISION = {
    "agent": AGENT,
    "category": "storage",
    "scenario": "which store the ledger writes go to",
    "reasoning": "Row locks keep the ledger's first-minute latency low.",
    "outcome": "Ledger writes take a row lock first.",
}
LOCK_CLAIM = "Row locks keep the ledger's first-minute latency under 20 ms"
LOCK_RUN = "Ran the ledger writes under production load with row locks: the p50 was 45 ms"


async def test_journey_refutation_raises_the_decision_note(ns: _Ns, model: _Model) -> None:
    decision = str((await ns.call("decision.record", **DECISION))["memory_key"])
    await ns.set("ledger/lock-claim", LOCK_CLAIM)
    await ns.set("ledger/lock-run", LOCK_RUN)
    rows = await ns.rows("ledger/lock-claim", "ledger/lock-run", decision)
    # A decision's text is its scenario, then its outcome and reasoning.
    outcome = "Decided Ledger writes take a row lock first"
    model.answer = lambda p: {
        "kinds": [
            _kind(p, LOCK_CLAIM, "hypothesis", "open"),
            _kind(p, LOCK_RUN, "experiment", "done"),
        ],
        "links": [
            _link(p, LOCK_RUN, LOCK_CLAIM, "refutes", "the p50 was 45 ms"),
            _link(p, outcome, LOCK_CLAIM, "depends_on", "Row locks keep the ledger's"),
        ],
    }
    out = await ns.capture(rows["ledger/lock-claim"], rows["ledger/lock-run"])
    assert out["suggested"] == 4, out
    listed = await ns.listed()
    assert set(listed) == {
        ns.kind_id("ledger/lock-claim", "hypothesis"),
        ns.kind_id("ledger/lock-run", "experiment"),
        ns.link_id("ledger/lock-run", "refutes", "ledger/lock-claim"),
        ns.link_id(decision, "depends_on", "ledger/lock-claim"),
    }
    results = await ns.decide("accept", *listed.values())
    assert all(r["decided"] for r in results), results
    for from_key, relation in ((decision, "depends_on"), ("ledger/lock-run", "refutes")):
        (edge,) = await ns.edges(from_key, relation)
        assert edge["to_key"] == "ledger/lock-claim" and ACCEPTOR in edge["author"]
    assert (await ns.kind("ledger/lock-run"))[:2] == ("experiment", "done")

    async def refuted() -> bool:
        return (await ns.kind("ledger/lock-claim"))[1:] == ("refuted", "ledger/lock-run")

    await eventually(refuted, max_wait=15.0, description="the hypothesis refuted by the run")

    async def noted() -> bool:
        got = await ns.call("memory.get", agent=AGENT, memory_key=decision)
        changes = [(c["key"], c["change"]) for c in got.get("upstream_changes", [])]
        return changes == [("ledger/lock-claim", "refuted")]

    await eventually(noted, max_wait=15.0, description="the decision notes the refutation")


async def test_accepting_a_hypothesis_kind_keeps_an_earlier_refutation(
    ns: _Ns, model: _Model
) -> None:
    await ns.call(
        "experiment.record",
        agent=AGENT,
        memory_key="exp:replay",
        name="replay",
        tried="Replayed the deploy trace with a warm cache.",
        result="The p99 latency was 80 ms, over the 50 ms the claim names.",
        status="done",
    )
    await ns.set("cache/warm", HYP_CLAIM)
    await ns.call(
        "memory.link", agent=AGENT, from_key="exp:replay", to_key="cache/warm", relation="refutes"
    )
    rows = await ns.rows("cache/warm", "exp:replay")
    model.answer = lambda p: {
        "kinds": [_kind(p, HYP_CLAIM, "hypothesis", "open")],
        # The edge is there already: the link is left out.
        "links": [_link(p, "Replayed the deploy trace", HYP_CLAIM, "refutes", "under 50 ms")],
    }
    out = await ns.capture(rows["cache/warm"])
    assert out["suggested"] == 1, out
    (s,) = (await ns.listed()).values()
    assert s["id"] == ns.kind_id("cache/warm", "hypothesis")
    (result,) = await ns.decide("accept", s)
    assert (result["decided"], result["recorded_kind"]) == (True, "hypothesis")

    async def refuted() -> bool:
        return await ns.kind("cache/warm") == ("hypothesis", "refuted", "exp:replay")

    await eventually(refuted, max_wait=15.0, description="the hypothesis refuted by the replay")


async def test_prompt_holds_only_rows_every_reader_of_the_new_rows_can_read(
    ns: _Ns, model: _Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = "Warming the cache at deploy keeps the p99 under 50 ms for the team"
    theirs = "Warming the cache at deploy keeps the p99 under 50 ms for user b"
    own = "Warming the cache at deploy keeps the p99 under 50 ms for user a"
    for key, claim, user in (
        ("hyp:team", team, "-"),
        ("hyp:b", theirs, "user-b"),
        ("hyp:a", own, "user-a"),
    ):
        await ns.call(
            "hypothesis.record", agent=AGENT, memory_key=key, name=key, claim=claim, user_id=user
        )
    wrote = await ns.set("cache/run", RUN_TEXT, user_id="user-a")
    async with _in_process.stores():
        from server.memory.store.reads import heads_by_ids

        mine = (await heads_by_ids(ns.org, ns.namespace, [wrote["memory_id"]]))[wrote["memory_id"]]
    assert mine.user_id == "user-a"
    found: set[str] = set()
    search = suggestions._search

    async def spied(*args: Any, **kw: Any) -> Any:
        hits = await search(*args, **kw)
        found.update(h.memory_key for h in hits)
        return hits

    monkeypatch.setattr(suggestions, "_search", spied)
    # The job's writer reads the whole namespace: the search finds every hypothesis.
    out = await ns.capture(mine, user_id="user-a")
    assert out["done"] == 1, out
    assert {"hyp:team", "hyp:b", "hyp:a"} <= found
    (prompt,) = model.prompts
    assert own in prompt and RUN_TEXT in prompt
    assert team not in prompt and theirs not in prompt


OLD_EXPORT = {
    "agent": AGENT,
    "category": "export",
    "scenario": "where the nightly export reads its rows from",
    "reasoning": "A dump of the ledger is consistent at one instant.",
    "outcome": "Export from a nightly dump of the ledger.",
}
NEW_EXPORT = {
    "agent": AGENT,
    "category": "export",
    "scenario": "where the export reads its rows from now",
    "reasoning": "The event stream replaces the nightly ledger dump, which no longer runs.",
    "outcome": "Export from the event stream.",
}


async def _accept_replaces(ns: _Ns, model: _Model, new: str, old: str) -> MemoryRow:
    """The model says the decision at `new` replaces the one at `old`, and the person
    accepts it: the older decision leaves `superseded` behind the new one, then the
    `supersedes` edge is written with the acceptor as its author. The older row as it
    reads after."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.reads import get_by_id

    rows = await ns.rows(old, new)
    model.answer = lambda p: {
        "links": [
            _link(
                p,
                "Export from the event stream",
                "Export from a nightly dump",
                "supersedes",
                "replaces the nightly ledger dump",
            )
        ]
    }
    out = await ns.capture(rows[new])
    assert out["suggested"] == 1, out
    (s,) = (await ns.listed()).values()
    assert s["id"] == ns.link_id(new, "supersedes", old)
    (result,) = await ns.decide("accept", s)
    assert result["decided"], result
    assert result["edge"] == {"from_key": new, "to_key": old, "relation": "supersedes"}
    async with _in_process.stores():
        retired = await get_by_id(
            rows[old].memory_id,
            org=ns.org,
            namespace=ns.namespace,
            scope=WHOLE_NAMESPACE,
            strong=True,
        )
    assert retired is not None
    assert (retired.status, retired.superseded_by) == ("superseded", rows[new].memory_id)
    (edge,) = await ns.edges(new, "supersedes")
    assert edge["to_key"] == old and ACCEPTOR in edge["author"]
    return retired


async def test_accept_supersedes_retires_the_older_decision(ns: _Ns, model: _Model) -> None:
    """A capture of a decision that says it replaces an older one: accepting the suggestion
    retires the older decision before the edge is written, and the older key names its
    successor. Fails when the edge is written and the older decision is still served as
    current."""
    from server.memory.app.decision_targets import key_states

    old = str((await ns.call("decision.record", **OLD_EXPORT))["memory_key"])
    new = str((await ns.call("decision.record", **NEW_EXPORT))["memory_key"])
    await _accept_replaces(ns, model, new, old)
    async with _in_process.stores():
        state = (await key_states(ns.org, ns.namespace, [old]))[old]
    assert not state.live
    assert (state.departure, state.successor_key) == ("superseded", new)


async def test_accept_supersedes_retires_a_recorded_decision_behind_an_extracted_one(
    ns: _Ns, model: _Model
) -> None:
    """The new decision is the capture's own extracted row, which stands below the
    decision `decision.record` asserted: the person read both and chose, so the accept
    retires the older one and flags neither for review. Fails when the older decision's
    standing refuses the accept (`not_permitted`) and leaves both rows `conflicted`."""
    old = str((await ns.call("decision.record", **OLD_EXPORT))["memory_key"])
    new = "export/source"
    await ns.set(
        new,
        "Export from the event stream: it replaces the nightly ledger dump, which no longer runs.",
        memory_type="decision",
        tags=list(CAPTURE_TAGS),
        source_trace="pipeline:set_from_messages",
    )
    rows = await ns.rows(old, new)
    assert (rows[new].source_class, rows[old].source_class) == ("extracted", "asserted")
    await _accept_replaces(ns, model, new, old)
    assert (await ns.rows(new))[new].status == "active"


async def test_no_decision_is_suggested_replaced_while_its_key_holds_another(
    ns: _Ns, model: _Model
) -> None:
    """The older key holds one person's decision and the team's: an accept retires only
    the decision its card shows and nothing at such a key, so the pass suggests neither.
    Fails when the team's decision is suggested replaced, a suggestion no accept takes."""
    theirs = {**OLD_EXPORT, "user_id": "user-b", "reasoning": "Bo's own job reads the dump."}
    old = str((await ns.call("decision.record", **theirs))["memory_key"])
    assert (await ns.call("decision.record", **OLD_EXPORT))["memory_key"] == old
    new = str((await ns.call("decision.record", **NEW_EXPORT))["memory_key"])
    rows = await ns.rows(old, new)
    model.answer = lambda p: {
        "links": [
            _link(
                p,
                "Export from the event stream",
                "Export from a nightly dump",
                "supersedes",
                "replaces the nightly ledger dump",
            )
        ]
    }
    out = await ns.capture(rows[new])
    assert (out["done"], out["suggested"]) == (1, 0), out
    assert await ns.listed() == {}


async def test_a_decision_adopted_from_a_kind_suggestion_is_never_suggested_replaced(
    ns: _Ns, model: _Model
) -> None:
    """A memory a person adopted as a decision through a kind suggestion keeps its own
    key, where `decision.record(supersedes=...)` retires nothing: the pass never suggests
    it replaced, and an accept of that link would leave it served and write no edge.
    Fails when the pass suggests a replacement no accept can take."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.reads import get_by_id

    old, dump = "export/nightly-dump", "Export from a nightly dump of the ledger."
    await ns.set(old, dump, tags=list(CAPTURE_TAGS))
    rows = await ns.rows(old)
    model.answer = lambda p: {"kinds": [_kind(p, dump, "decision")]}
    assert (await ns.capture(rows[old]))["suggested"] == 1
    (adopt,) = (await ns.listed()).values()
    (adopted,) = await ns.decide("accept", adopt)
    assert (adopted["decided"], adopted["recorded_kind"]) == (True, "decision"), adopted
    new = str((await ns.call("decision.record", **NEW_EXPORT))["memory_key"])
    rows = await ns.rows(old, new)
    assert rows[old].memory_type == "decision"
    model.answer = lambda p: {
        "links": [
            _link(
                p,
                "Export from the event stream",
                dump,
                "supersedes",
                "replaces the nightly ledger dump",
            )
        ]
    }
    out = await ns.capture(rows[new])
    assert (out["done"], out["suggested"]) == (1, 0), out
    prompt = model.prompts[-1]
    assert f"[{_Prompt(prompt)(dump)}] (decision" in prompt
    assert await ns.listed() == {}
    # The link the pass left out, stored as the pass stores one: its accept retires nothing.
    s = pending(rows[new], rows[old], at=naive_utc_now_ms(), relation="supersedes")
    async with _in_process.stores():
        await store.put_suggestions([s])
    (result,) = await ns.decide("accept", s | {"content_sha256": domain.content_sha256(s)})
    answer = (result["decided"], result["state"], result["code"])
    assert answer == (False, "pending", "not_found"), result
    async with _in_process.stores():
        kept = await get_by_id(
            rows[old].memory_id,
            org=ns.org,
            namespace=ns.namespace,
            scope=WHOLE_NAMESPACE,
            strong=True,
        )
    assert kept is not None and kept.status == "active"
    assert await ns.edges(new, "supersedes") == []
