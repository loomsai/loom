"""Who reads which knowledge reports, over the wire with tokens of distinct people: a
reporter finds their own reports again, an admin lists every report and the ones assigned
to them, a cut list says so, a report with no target is resolved by a reference that
names only what the whole namespace is served, and a report whose target was deleted
keeps its words for its reporter alone until the reporter's erasure removes it."""

from __future__ import annotations

import asyncio
import secrets
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core import pg  # noqa: E402
from server.core.ch import get_client  # noqa: E402
from server.erasure.store import steps_ledgers, steps_pg  # noqa: E402
from server.knowledge.store import reports as reports_store  # noqa: E402
from tests.integration._eventually import overrides_adopted  # noqa: E402
from tests.integration._publisher_wait import publisher_wait_s  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402


class _Team:
    """One org with one namespace of its own name and tokens of distinct people in it."""

    def __init__(self, base: str, mint: Callable[..., str], label: str) -> None:
        self.base, self.mint = base, mint
        self.org = unique_org(label)
        self.tag = secrets.token_hex(3)
        self.ns = f"reports-{self.tag}"
        self.http = httpx.AsyncClient(base_url=base, timeout=60.0)

    def name(self, who: str) -> str:
        return f"{who}-{self.tag}"

    def token(self, who: str, role: str) -> str:
        """A person's token: two roles of one name are two tokens of one person."""
        return str(
            self.mint(
                org=self.org,
                namespaces=[self.ns],
                roles=[role],
                subject=self.name(who),
                is_service_account=False,
            )
        )

    async def send(self, token: str, op: str, /, **body: Any) -> httpx.Response:
        """The op's answer; a call the namespace's rate limit refuses waits and is sent
        again: submit, update and evidence share the bucket of the namespace's document
        writes, and the list and the read share the one of its other knowledge reads."""
        scope = {"org": self.org, "namespace": self.ns}
        headers = {"Authorization": f"Bearer {token}"}
        # Under the Postgres authority a redaction waits out the version's publishers.
        timeout = 60.0 + (publisher_wait_s() if op == "memory.redact" else 0.0)
        for _ in range(60):
            got = await self.http.post(
                f"/v1/{op}", json={**scope, **body}, headers=headers, timeout=timeout
            )
            if got.status_code != 429:
                break
            await asyncio.sleep(float(got.json()["detail"].get("retry_after_s") or 1))
        return got

    async def paced(self, *, clear: bool = False) -> None:
        """Raise, or with `clear` restore, the caps of this team's own org and namespace
        with the operator's override, as the leakage suite's seed does: a burst of calls
        is then the test's own pace. Both classes the report ops draw on are raised: the
        writes' and the reads'. Every other namespace pays what it paid."""
        operator = self.mint(org="*", roles=["platform_admin"], subject="reports-operator")
        cap = {"clear": True} if clear else {"capacity": 2000, "rate": 400}
        for op_class in ("knowledge.add", "knowledge.read"):
            for scope in ({"namespace": self.ns}, {"org": self.org}):
                got = await self.http.post(
                    "/v1/admin/ratelimit.set",
                    json={**scope, "op_class": op_class, **cap},
                    headers={"Authorization": f"Bearer {operator}"},
                )
                assert got.status_code == 200, got.text[:300]
        await overrides_adopted()

    async def call(self, token: str, op: str, /, **body: Any) -> dict[str, Any]:
        got = await self.send(token, op, **body)
        assert got.status_code == 200, f"{op}: {got.status_code} {got.text[:300]}"
        return dict(got.json())

    async def listed(self, token: str, /, **filters: Any) -> tuple[set[str], bool]:
        out = await self.call(token, "knowledge.reports.list", **filters)
        return {r["report_id"] for r in out["reports"]}, out["truncated"]

    async def report(self, token: str, report_id: str) -> dict[str, Any]:
        got = await self.call(token, "knowledge.reports.get", report_id=report_id)
        assert got["found"] is True, report_id
        return dict(got["report"])


@pytest.fixture
async def team(control_plane_url: str, mint_test_token: Callable[..., str]) -> AsyncIterator[_Team]:
    made = _Team(control_plane_url, mint_test_token, "reportsr")
    yield made
    await made.http.aclose()


async def test_a_reporter_finds_their_report_again(team: _Team) -> None:
    ann, ben = team.token("ann", "writer"), team.token("ben", "writer")
    admin = team.token("mia", "admin")
    key = {"agent": "cli", "memory_key": "pricing/plan"}
    await team.call(ann, "memory.set", **key, value="The plan is $10 a month.")
    row = await team.call(ann, "memory.get", **key)
    about = {"kind": "outdated", "target_kind": "memory", "target_key": "pricing/plan"}
    hers = (
        await team.call(
            ann, "knowledge.reports.submit", agent="cli", problem="It is $20 now.", **about
        )
    )["report_id"]
    his = (
        await team.call(
            ben, "knowledge.reports.submit", agent="cli", kind="missing", problem="No refunds page."
        )
    )["report_id"]

    # Each reporter lists their own and only their own, whatever their token's role.
    for token in (ann, team.token("ann", "viewer")):
        for filters in ({}, {"filed_by_me": True}, {"reporter": team.name("ann")}):
            assert await team.listed(token, **filters) == ({hers}, False), filters
        assert await team.listed(token, reporter=team.name("ben")) == (set(), False)
    assert await team.listed(ben) == ({his}, False)
    # They filed and hold none: no report is assigned to a reporter.
    assert await team.listed(ann, assigned_to_me=True) == (set(), False)

    # An admin lists every report, and the ones they took.
    assert await team.listed(admin) == ({hers, his}, False)
    assert await team.listed(admin, assigned_to_me=True) == (set(), False)
    await team.call(admin, "knowledge.reports.update", report_id=hers, action="take")
    assert await team.listed(admin, assigned_to_me=True) == ({hers}, False)
    assert await team.listed(admin, filed_by_me=True) == (set(), False)
    assert await team.listed(admin, assignee=team.name("mia")) == ({hers}, False)

    # One row more than the page was asked for: a cut page says so, a whole one does not.
    cut, truncated = await team.listed(admin, limit=1)
    assert (len(cut), truncated) == (1, True)
    assert await team.listed(admin, limit=2) == ({hers, his}, False)

    # The detail says whether the caller filed it, and which memory row it is about.
    identity = (row["agent"], row["user_id"], row["session_id"])
    for token, mine in ((ann, True), (admin, False)):
        got = await team.report(token, hers)
        assert got["filed_by_me"] is mine
        assert (got["target_agent"], got["target_user_id"], got["target_session_id"]) == identity
    targetless = await team.report(ben, his)
    assert targetless["filed_by_me"] is True
    assert {targetless[f"target_{part}"] for part in ("agent", "user_id", "session_id")} == {""}
    # A caller who neither filed nor administers it is answered as for a missing report.
    assert (await team.call(ben, "knowledge.reports.get", report_id=hers))["found"] is False

    # The two person filters do not go beside the names they stand for.
    for pair in ({"assigned_to_me": True, "assignee": "x"}, {"filed_by_me": True, "reporter": "x"}):
        refused = await team.send(admin, "knowledge.reports.list", **pair)
        assert refused.status_code == 422, refused.text[:300]


@pytest.mark.usefixtures("ch_target_required")
async def test_removing_a_target_leaves_the_words_with_the_reporter(team: _Team) -> None:
    ch = get_client()
    await ch.connect()
    try:
        await _removal(team)
    finally:
        await ch.disconnect()


async def _removal(team: _Team) -> None:
    ann, admin = team.token("ann", "writer"), team.token("mia", "admin")
    uri = "docs/pricing.md"
    key = {"agent": "cli", "memory_key": "pricing/plan"}
    await team.call(ann, "memory.set", **key, value="The plan is $10 a month.")
    await team.call(
        ann, "knowledge.add", source_uri=uri, title="Pricing", content="The plan is $10 a month."
    )
    doc = await team.call(ann, "knowledge.get", source_uri=uri)
    words = {"problem": "It is $20 now.", "suggested_correction": "Say $20 a month."}
    filing = {"agent": "cli", "kind": "outdated", **words}
    on_memory = (
        await team.call(
            ann,
            "knowledge.reports.submit",
            target_kind="memory",
            target_key="pricing/plan",
            **filing,
        )
    )["report_id"]
    on_document = (
        await team.call(
            ann,
            "knowledge.reports.submit",
            target_kind="document",
            target_key=uri,
            target_doc_id=doc["doc_id"],
            **filing,
        )
    )["report_id"]
    reports = (on_memory, on_document)
    await team.call(
        admin,
        "knowledge.reports.update",
        report_id=on_memory,
        action="dismiss",
        reason="The page already says $20.",
    )
    # While the target is there, an admin who reads it reads the words and the reason.
    seen = await team.report(admin, on_memory)
    assert (seen["problem"], seen["reason"]) == (words["problem"], "The page already says $20.")

    async def stored() -> list[dict[str, Any] | None]:
        return [await reports_store.latest(team.org, team.ns, rid) for rid in reports]

    before = await stored()
    assert all(before)
    assert (await team.call(ann, "memory.delete", **key))["tombstoned"] is True
    assert (await team.call(ann, "knowledge.delete", source_uri=uri))["deleted"] is True
    # Deleting a target deletes no report and clears none of its columns.
    assert await stored() == before

    for rid in reports:
        # An admin sees that the target is gone, without anyone's words about it.
        gone = await team.report(admin, rid)
        assert (gone["target_readable"], gone["target_changed"]) == (False, True), rid
        assert (gone["problem"], gone["suggested_correction"], gone["reason"]) == ("", "", ""), rid
        # The reporter reads their own words, and no maintainer's reason.
        own = await team.report(ann, rid)
        assert (own["target_readable"], own["target_changed"]) == (False, True), rid
        assert {name: own[name] for name in words} == words, rid
        assert own["reason"] == "", rid
    assert await team.listed(ann) == (set(reports), False)

    # The reports leave with their reporter's erasure, run by the step of the store that
    # holds them, and a second run finds nothing.
    spelling = team.name("ann").lower()
    erase = (
        steps_pg.delete_pg_reports_by_user
        if pg.enabled()
        else steps_ledgers.delete_knowledge_reports_by_user
    )
    assert await erase(team.org, [spelling]) > 0
    assert await erase(team.org, [spelling]) == 0
    for token in (ann, admin):
        for rid in reports:
            got = await team.call(token, "knowledge.reports.get", report_id=rid)
            assert got["found"] is False, rid
    assert await team.listed(admin) == (set(), False)


PEOPLE, FILED, LISTS = 8, 5, 20


async def test_listing_while_reports_are_filed_never_serves_another_caller_s_row(
    team: _Team,
) -> None:
    people = [f"p{n}" for n in range(PEOPLE)]
    filed: dict[str, set[str]] = {who: set() for who in people}
    served: dict[str, set[str]] = {who: set() for who in people}
    done: dict[str, asyncio.Event] = {who: asyncio.Event() for who in people}

    async def file(who: str) -> None:
        token = team.token(who, "writer")
        try:
            for n in range(FILED):
                body = {"agent": "cli", "kind": "missing", "problem": f"{who} misses page {n}."}
                for _ in range(100):
                    got = await team.send(token, "knowledge.reports.submit", **body)
                    if got.status_code != 503:  # a busy write fence: sent again
                        break
                    await asyncio.sleep(0.05)
                assert got.status_code == 200, got.text[:300]
                filed[who].add(got.json()["report_id"])
        finally:
            done[who].set()

    async def listing(who: str) -> None:
        token = team.token(who, "viewer")
        made = 0
        while made < LISTS or not done[who].is_set():
            ids, truncated = await team.listed(token)
            assert truncated is False
            served[who] |= ids
            made += 1

    await team.paced()
    try:
        await asyncio.gather(*(file(who) for who in people), *(listing(who) for who in people))
    finally:
        await team.paced(clear=True)

    for who in people:
        assert len(filed[who]) == FILED, who
        # No list, at any moment of the run, served a row another caller filed.
        assert served[who] <= filed[who], who
        assert await team.listed(team.token(who, "viewer")) == (filed[who], False), who
    every = set().union(*filed.values())
    assert len(every) == PEOPLE * FILED
    assert await team.listed(team.token("mia", "admin")) == (every, False)


async def test_a_reference_names_only_what_the_whole_namespace_is_served(team: _Team) -> None:
    """Over the wire, with the fleet gate reading the server's own heartbeat. A key only
    a user's row or another namespace holds is refused with the detail of a key nothing
    holds, so the answer confirms neither; the namespace-wide fact resolves the report,
    and its reporter reads the reference with the revision the server read."""
    ann, admin = team.token("ann", "writer"), team.token("mia", "admin")
    filed = await team.call(
        ann, "knowledge.reports.submit", agent="cli", kind="missing", problem="No refunds page."
    )
    report_id = filed["report_id"]
    await team.call(
        ann,
        "memory.set",
        agent="cli",
        user_id=team.name("ann"),
        memory_key="refunds/private",
        value="Ann's note on refunds.",
    )
    # The same org's other namespace holds a fact under a key this one does not.
    other = f"{team.ns}-other"
    elsewhere = team.mint(org=team.org, namespaces=[other], roles=["writer"], subject="eve")
    wrote = await team.http.post(
        "/v1/memory.set",
        json={
            "org": team.org,
            "namespace": other,
            "agent": "cli",
            "memory_key": "refunds/elsewhere",
            "value": "Refunds elsewhere take 30 days.",
        },
        headers={"Authorization": f"Bearer {elsewhere}"},
    )
    assert wrote.status_code == 200, wrote.text[:300]

    resolve = {"report_id": report_id, "action": "resolve", "resolution_kind": "memory"}
    details = []
    for memory_key in ("refunds/private", "refunds/elsewhere", "refunds/absent"):
        got = await team.send(
            admin,
            "knowledge.reports.update",
            **resolve,
            resolution_key=memory_key,
            resolution_agent="cli",
        )
        assert got.status_code == 422, got.text[:300]
        detail = got.json()["detail"]
        details.append((detail["code"], detail["reason"], detail["message"]))
    assert len(set(details)) == 1
    assert details[0][:2] == ("VALIDATION_FAILED", "reference_gone")
    # Words are not a reference, and a caller below admin resolves nothing.
    words = await team.send(
        admin,
        "knowledge.reports.update",
        report_id=report_id,
        action="resolve",
        resolution_revision="See the FAQ.",
    )
    assert words.status_code == 422, words.text[:300]
    assert words.json()["detail"]["reason"] == "reference_missing"
    below = await team.send(
        ann,
        "knowledge.reports.update",
        **resolve,
        resolution_key="refunds/absent",
        resolution_agent="cli",
    )
    assert below.status_code == 403, below.text[:300]
    # No refusal wrote a version.
    unchanged = await team.report(ann, report_id)
    assert (unchanged["state"], unchanged["version"], unchanged["resolution_kind"]) == (
        "open",
        1,
        "",
    )

    key = {"agent": "cli", "memory_key": "refunds/policy"}
    await team.call(admin, "memory.set", **key, value="Refunds are paid within 14 days.")
    fact = await team.call(admin, "memory.get", **key)
    done = await team.call(
        admin,
        "knowledge.reports.update",
        **resolve,
        resolution_key="refunds/policy",
        resolution_agent="cli",
    )
    assert (done["state"], done["version"]) == ("resolved", 2)
    for token in (ann, admin):
        got = await team.report(token, report_id)
        assert (
            got["resolution_kind"],
            got["resolution_key"],
            got["resolution_agent"],
            got["resolution_revision"],
        ) == ("memory", "refunds/policy", "cli", fact["version_text"])


async def test_the_fold_matches_the_reports_filed(team: _Team) -> None:
    """Reports by two people, in two runs and in none, about two versions of a memory and
    one document, and one about nothing. The fold's rows and counts are the ones the
    flat list read whole gives, each row's revision filter lists the reports the row
    counted, a caller below admin folds only their own, and a cut fold says so."""
    ann, ben = team.token("ann", "writer"), team.token("ben", "writer")
    admin = team.token("mia", "admin")
    uri = "docs/pricing.md"
    key = {"agent": "cli", "memory_key": "pricing/plan"}
    await team.paced()
    try:
        for run_id in ("r1", "r2"):
            await team.call(ann, "run.begin", agent="cli", run_id=run_id, goal="Quote the plan.")
        await team.call(
            ann, "knowledge.add", source_uri=uri, title="Pricing", content="The plan is $10."
        )
        doc = await team.call(ann, "knowledge.get", source_uri=uri)
        on_memory = {"agent": "cli", "target_kind": "memory", "target_key": "pricing/plan"}
        on_document = {
            "agent": "cli",
            "target_kind": "document",
            "target_key": uri,
            "target_doc_id": doc["doc_id"],
        }

        async def file(token: str, kind: str, problem: str, **body: Any) -> str:
            filed = await team.call(
                token, "knowledge.reports.submit", kind=kind, problem=problem, **body
            )
            return str(filed["report_id"])

        await team.call(ann, "memory.set", **key, value="The plan is $10 a month.")
        first = (await team.call(ann, "memory.get", **key))["version_text"]
        await file(ann, "outdated", "It is $20 now.", run_id="r1", **on_memory)
        await file(ann, "incorrect", "It was never $10.", run_id="r2", **on_memory)
        await file(ben, "outdated", "It is $20 now.", run_id="r1", **on_memory)
        await team.call(ann, "memory.set", **key, value="The plan is $15 a month.")
        second = (await team.call(ann, "memory.get", **key))["version_text"]
        assert second != first
        await file(ben, "outdated", "It is $20 now, not $15.", **on_memory)
        await file(ann, "outdated", "The page is old.", **on_document)
        await file(ben, "outdated", "The page is old.", run_id="r2", **on_document)
        await file(ben, "missing", "No refunds page.", agent="cli")
    finally:
        await team.paced(clear=True)

    out = await team.call(admin, "knowledge.reports.list", group_by=["target"], limit=200)
    assert (out["reports"], out["truncated"]) == ([], False)
    assert "ignored_args" not in out
    flat = (await team.call(admin, "knowledge.reports.list", limit=200))["reports"]
    assert len(flat) == 7

    # The same fold made from the flat list read whole, a report's run from its get.
    expected: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in flat:
        if not row["target_kind"]:
            continue
        group = expected.setdefault(
            (row["target_kind"], row["target_key"], row["target_version_text"]),
            {"reports": 0, "reporters": set(), "runs": set(), "last": ""},
        )
        group["reports"] += 1
        group["reporters"].add(row["reporter"])
        group["runs"].add((await team.report(admin, row["report_id"]))["run_id"])
        group["last"] = max(group["last"], row["created_at"])
    got = {(t["target_kind"], t["target_key"], t["target_version_text"]): t for t in out["targets"]}
    assert (
        set(got)
        == set(expected)
        == {
            ("memory", "pricing/plan", first),
            ("memory", "pricing/plan", second),
            ("document", uri, str(doc["revision"])),
        }
    )
    assert len(out["targets"]) == 3
    for group, counted in expected.items():
        row = got[group]
        assert row["report_count"] == counted["reports"], group
        assert row["reporter_count"] == len(counted["reporters"]), group
        assert row["run_count"] == len(counted["runs"] - {""}), group
        assert row["last_reported_at"] == counted["last"], group
    assert [
        (row["report_count"], row["reporter_count"], row["run_count"])
        for row in (got[("memory", "pricing/plan", v)] for v in (first, second))
    ] == [(3, 2, 2), (1, 1, 0)]
    assert got[("document", uri, str(doc["revision"]))]["run_count"] == 1
    # The reported revision last comes first; a memory row names its identity tuple and
    # a document none; a version above 2^53 is exact as text.
    assert [t["last_reported_at"] for t in out["targets"]] == sorted(
        (t["last_reported_at"] for t in out["targets"]), reverse=True
    )
    identity = ("target_agent", "target_user_id", "target_session_id")
    for (kind, _, version), row in got.items():
        assert tuple(row[part] for part in identity) == (
            ("cli", "-", "-") if kind == "memory" else ("", "", "")
        )
        assert str(row["target_version"]) == version
        # No word and no name of a report.
        assert not {"problem", "reason", "reporter", "assignee", "report_id"} & set(row)

    # The list a row opens holds the reports the row counted.
    for (kind, target_key, version), row in got.items():
        opened = await team.call(
            admin,
            "knowledge.reports.list",
            target_kind=kind,
            target_key=target_key,
            target_version=version,
            limit=200,
        )
        assert len(opened["reports"]) == row["report_count"], (kind, version)
        assert {r["target_version_text"] for r in opened["reports"]} == {version}

    # A caller below admin folds the reports they filed and no other.
    for token in (ben, team.token("ben", "viewer")):
        own = await team.call(token, "knowledge.reports.list", group_by=["target"])
        assert {
            (t["target_kind"], t["target_version_text"]): (
                t["report_count"],
                t["reporter_count"],
                t["run_count"],
            )
            for t in own["targets"]
        } == {
            ("memory", first): (1, 1, 1),
            ("memory", second): (1, 1, 0),
            ("document", str(doc["revision"])): (1, 1, 1),
        }
        named = await team.call(
            token, "knowledge.reports.list", group_by=["target"], reporter=team.name("ann")
        )
        assert (named["targets"], named["truncated"]) == ([], False)

    # One row more than the limit: a cut fold says so, and holds the newest.
    cut = await team.call(admin, "knowledge.reports.list", group_by=["target"], limit=2)
    assert (cut["targets"], cut["truncated"]) == (out["targets"][:2], True)
    # The filters narrow the fold as they narrow the list.
    incorrect = await team.call(
        admin, "knowledge.reports.list", group_by=["target"], kinds=["incorrect"]
    )
    assert [
        (t["target_version_text"], t["report_count"], t["reporter_count"], t["run_count"])
        for t in incorrect["targets"]
    ] == [(first, 1, 1, 1)]
    # Another fold, and a revision with no item, are refused.
    for body in ({"group_by": ["reporter"]}, {"target_version": 3}, {"target_version": "x"}):
        refused = await team.send(admin, "knowledge.reports.list", **body)
        assert refused.status_code == 422, (body, refused.text[:300])
