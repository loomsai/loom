"""curator.status against a live Loom + ClickHouse.

A namespace admin with a whole-namespace token reads the report; a writer, a token
narrowed to one user and an admin of another namespace are refused. The proposal counts
follow the queue as proposals are filed and decided. A fact with a harm report or a
failed graded run is flagged, and the write its finding names runs with the person's
new value and is refused once the fact changed; a high-sensitivity fact is listed with
no write. A fact whose linked code changed, or that carries the source-changed tag, is
stale. A fact served on three of the last seven days is a pin candidate, and the write
its finding names pins it; so is a fact three readers were served in those days, by the
read record, and each candidate carries its days, readers and sessions. A pinned fact
with no `used` label in thirty days is an unpin candidate once some fact of the namespace
has one. A namespace with no rows answers zeros. The proposals accepted and rejected
are counted over 7 and 30 days, and the drafted answers accepted, rejected and
rewritten over 30; `loom curator status` prints both.

The stale-link case runs the handler in-process against the same ClickHouse, since a
code link needs a registered repository; the rest go over HTTP. Served days, receipts
and usage labels of earlier days are planted in their tables: a read today is one day.
So are a month of decisions and a namespace of decided candidates: no op writes that
many in a test's time.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from loom import cli_curator

from server.memory.app.curator_opinions import hash_prefix
from server.memory.domain import curator as codes
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.tasks.domain.session_runs import (
    PASS_AGENT,
    PASS_GOAL,
    PASS_VERSION_BASE,
    REQUEST_GOAL,
    pass_run_id,
    request_run_id,
)
from tests.integration import _knowledge_reports
from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration.test_curator_draft_candidate import _seed

pytestmark = pytest.mark.asyncio

NO_PROPOSALS = {
    "pending": 0,
    "oldest_days": 0,
    "filed_7d": 0,
    "decided_7d": 0,
    "over_scan_cap": False,
    "unavailable": "",
    # No pending proposal has a model's opinion: the namespace's mode is not `assist`.
    "with_opinion": 0,
    "opinion_withheld": 0,
    # No proposal was decided in 30 days, and no row holds an opinion a decision
    # could go against.
    "accepted_7d": 0,
    "rejected_7d": 0,
    "accepted_30d": 0,
    "rejected_30d": 0,
    "overridden_30d": 0,
    "overridden_since": None,
    "overridden_unavailable": "",
}
# A section with no finding. Only `stale` ever sets `citing_unavailable`.
NO_FINDINGS: dict[str, Any] = {
    "items": [],
    "unavailable": "",
    "partial": None,
    "citing_unavailable": "",
}
# No report is open: the counts were read, and each is zero.
NO_REPORTS: dict[str, Any] = {
    "missing": 0,
    "incorrect": 0,
    "outdated": 0,
    "remove": 0,
    "oldest_at": None,
    "documents": [],
    "not_listed": 0,
    "unavailable": "",
}
# The `flagged` section with no finding, which also carries the open reports.
NO_FLAGGED: dict[str, Any] = {
    **NO_FINDINGS,
    "reports": NO_REPORTS,
    "corrections_unavailable": False,
}
NO_PRIMER = {
    "guide_tokens": 0,
    "guide_budget_tokens": 200,
    "pinned": 0,
    "pinned_tokens": 0,
    "pinned_budget_tokens": 500,
    "over": False,
    "unavailable": "",
}
# Nothing is under stewardship and the namespace named no reminder inbox.
NO_STEWARDSHIP = {
    "by_state": {},
    "nobody_to_act": 0,
    "reminder_inbox": "",
    "inbox_ok": False,
    "last_reminder": None,
    "unavailable": "",
}
# No drafted answer waits for review, 20 is the most that may wait, and none was
# decided in 30 days.
NO_DRAFTS: dict[str, Any] = {
    "open": 0,
    "cap": 20,
    "items": [],
    "unavailable": "",
    "accepted_30d": 0,
    "rejected_30d": 0,
    "rewritten_30d": 0,
}


def _ago(days: int) -> datetime:
    """This moment `days` days ago, in UTC, as the tables keep time."""
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=days)


class _Namespace:
    """One fresh namespace of a fresh org, and the tokens of the people who use it."""

    def __init__(self, client: httpx.AsyncClient, mint_test_token: Any) -> None:
        self.client = client
        self.org, self.ns = unique_org("curator"), f"cur-{uuid.uuid4().hex[:6]}"
        self.scope = {"org": self.org, "namespace": self.ns}
        self._mint = mint_test_token
        self.admin = self.token("admin")
        self.writer = self.token("writer")

    def token(self, role: str, *, namespace: str = "", **claims: Any) -> str:
        return self._mint(
            org=self.org,
            namespaces=[namespace or self.ns],
            roles=[role],
            **{"subject": f"curator-{role}", **claims},
        )

    async def call(
        self, op: str, body: dict[str, Any] | None = None, *, token: str = "", expect: int = 200
    ) -> Any:
        r = await self.client.post(
            f"/v1/{op}",
            json={**self.scope, **(body or {})},
            headers={"Authorization": f"Bearer {token or self.admin}"},
        )
        assert r.status_code == expect, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    async def remember(self, key: str, value: Any, **more: Any) -> dict[str, Any]:
        return await self.call(
            "memory.set", {"agent": "bot", "memory_key": key, "value": value, **more}
        )

    async def served_hash(self, key: str) -> str:
        """The content hash `memory.get` serves for the fact, which a guarded write compares."""
        got = await self.call("memory.get", {"agent": "bot", "memory_key": key})
        return str(got["content_sha256"])

    async def report_harm(self, fact: dict[str, Any], weight: int) -> None:
        body = {"memory_id": fact["memory_id"], "outcome": "negative", "weight": weight}
        assert (await self.call("memory.outcome", body))["recorded"] is True

    async def status(self, *sections: str, **more: Any) -> dict[str, Any]:
        return await self.call("curator.status", {"sections": list(sections), **more})

    async def pin(self, key: str, value: str) -> dict[str, Any]:
        pinned = await self.call("memory.pin", {"agent": "bot", "memory_key": key, "value": value})
        assert pinned["pinned"] is True
        return pinned

    def row(self, key: str) -> dict[str, str]:
        """The arguments that address the fact `remember` wrote under `key`."""
        return {**self.scope, "agent": "bot", "user_id": "-", "session_id": "-", "memory_key": key}

    def serve(
        self, ch: Any, fact: dict[str, Any], *days_ago: int, agents: tuple[str, ...] = ("bot",)
    ) -> None:
        """Plant the served rows of `fact` for each of the days, one for each agent label."""
        ch.insert(
            "loom.memory_served_daily",
            [
                [self.org, self.ns, uuid.UUID(fact["memory_id"]), agent, _ago(d).date(), 1, _ago(d)]
                for d in days_ago
                for agent in agents
            ],
            column_names=["org", "namespace", "memory_id", "agent", "day", "served", "last_at"],
        )

    def read(
        self,
        ch: Any,
        key: str,
        reader: str,
        *days_ago: int,
        user: str = "-",
        session: str = "-",
        operation: str = "memory.search",
        consumer: str = "",
    ) -> None:
        """Plant one receipt of a read of `key` for each of the days: made under the token
        subject `reader`, as `user` in `session`, through `operation`, by the client
        `consumer`."""
        ch.insert(
            "loom.read_receipts",
            [
                [
                    datetime.now(UTC) - timedelta(days=d),
                    self.org,
                    self.ns,
                    "memory",
                    key,
                    operation,
                    reader,
                    user,
                    session,
                    consumer,
                ]
                for d in days_ago
            ],
            column_names=[
                "ts",
                "org",
                "namespace",
                "kind",
                "item_key",
                "operation",
                "actor",
                "user_id",
                "session_id",
                "consumer",
            ],
        )

    def receipts(self, ch: Any, key: str, **equals: str) -> set[str]:
        """The token subjects the read record holds a receipt of `key` for, narrowed by
        column equality."""
        where = "".join(f" AND {column} = {{{column}:String}}" for column in equals)
        rows = ch.query(
            "SELECT DISTINCT actor FROM loom.read_receipts"
            " WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'memory'"
            f" AND item_key = {{key:String}}{where}",
            parameters={"org": self.org, "ns": self.ns, "key": key, **equals},
        ).result_rows
        return {str(actor) for (actor,) in rows}

    async def pinnable(self) -> list[tuple[str, int, int | None, int | None]]:
        """The pin candidates of a section that leaves none out: each one's key with its
        days, readers and sessions."""
        section = (await self.status("pin"))["pin"]
        assert (section["unavailable"], section["partial"]) == ("", None), section
        assert {i["code"] for i in section["items"]} <= {"served_often"}
        return [
            (i["memory_key"], i["count"], i["readers"], i["sessions"]) for i in section["items"]
        ]

    def label_used(self, ch: Any, fact: dict[str, Any], days_ago: int) -> None:
        """Plant one `used` label of `fact`, written `days_ago` days ago."""
        ch.insert(
            "loom.memory_usage_events",
            [[uuid.UUID(fact["memory_id"]), self.org, self.ns, "used", 1, _ago(days_ago)]],
            column_names=["memory_id", "org", "namespace", "event_type", "event_count", "ts"],
        )


@pytest.fixture
async def space(control_plane_url: str, mint_test_token: Any):
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
        yield _Namespace(client, mint_test_token)


def _listed(section: dict[str, Any]) -> list[tuple[str, str, int]]:
    return [(i["memory_key"], i["code"], i["count"]) for i in section["items"]]


async def test_status_needs_admin_and_a_whole_namespace_scope(space: _Namespace) -> None:
    out = await space.call("curator.status")
    assert (out["proposals"], out["flagged"], out["stale"]) == (
        NO_PROPOSALS,
        NO_FLAGGED,
        NO_FINDINGS,
    )
    below = await space.call("curator.status", token=space.writer, expect=403)
    assert below["detail"]["code"] == "AUTH_INSUFFICIENT", below
    # An admin whose token reads one user's rows: the report counts the whole namespace.
    narrowed = space.token("admin", read_scope="own_user", read_user_id="u1")
    refused = await space.call("curator.status", token=narrowed, expect=403)
    assert refused["detail"]["code"] == "AUTH_INSUFFICIENT", refused
    assert "read scope" in refused["detail"]["message"]
    elsewhere = space.token("admin", namespace=f"{space.ns}-other")
    await space.call("curator.status", token=elsewhere, expect=403)
    await space.call("curator.status", {"sections": ["everything"]}, expect=422)
    await space.call("curator.status", {"limit": 51}, expect=422)


async def test_proposal_counts_follow_the_queue(space: _Namespace) -> None:
    await space.call("namespace.register", {"owner_email": "owner@example.com"})
    await space.remember("standing-fact", "Invoices go out on the first of the month.")
    for key in ("lesson-a", "lesson-b"):
        filed = await space.remember(key, f"A lesson a run drew, filed as {key}.", proposed=True)
        assert filed["status"] == "proposed"
    out = await space.status("proposals")
    assert out["proposals"] == {**NO_PROPOSALS, "pending": 2, "filed_7d": 2}
    # Only the section asked for is computed.
    assert (out["flagged"], out["stale"]) == (None, None)

    decided = await space.call(
        "memory.proposal_decide",
        {
            "decision": "reject",
            "memory_keys": ["lesson-b"],
            # A rejection names the text it rejects: `filed` is the write of lesson-b.
            "approved_sha256": {"lesson-b": filed["content_sha256"]},
            "reason": "restates lesson-a",
        },
    )
    assert decided["decided"] == 1, decided

    async def counted() -> bool:
        # A rejected proposal was still filed this week; the audit row lands after the write.
        want = {
            **NO_PROPOSALS,
            "pending": 1,
            "filed_7d": 2,
            "decided_7d": 1,
            "rejected_7d": 1,
            "rejected_30d": 1,
        }
        return (await space.status("proposals"))["proposals"] == want

    await eventually(counted, description="one pending, two filed, one decided")


async def test_a_harmed_fact_is_flagged_and_its_apply_runs(
    space: _Namespace,
    control_plane_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    harmed = await space.remember("refund-window", "Refunds are accepted for 30 days.")
    # An object with a null field: the hash a read serves for it is not the stored column.
    plan = await space.remember("plan-terms", {"plan": "base", "discount": None})
    secret = await space.remember("door-code", "The side door opens with 4417.", sensitivity="high")
    await space.remember("retry-policy", "Uploads are retried three times.")
    await space.remember("office-hours", "Support answers from nine to five.")

    await space.report_harm(secret, 3)
    await space.report_harm(harmed, 2)
    await space.report_harm(plan, 1)
    run = await space.call("run.begin", {"agent": "bot", "goal": "answer a ticket"})
    await space.call(
        "run.complete",
        {"run_id": run["run_id"], "status": "completed", "memories_used": ["retry-policy"]},
    )
    await space.call("run.grade", {"run_id": run["run_id"], "grade": "fail", "source": "reviewer"})

    async def flagged() -> dict[str, Any] | None:
        section = (await space.status("flagged"))["flagged"]
        return section if len(section["items"]) == 4 else None

    section = await eventually(flagged, description="the harmed and the failed facts flagged")
    # Harm reports first, most first, then failed graded runs; the fact nothing happened
    # to is not listed.
    assert _listed(section) == [
        ("door-code", "harm_reported", 3),
        ("refund-window", "harm_reported", 2),
        ("plan-terms", "harm_reported", 1),
        ("retry-policy", "graded_fails", 1),
    ]
    assert [i["title"] for i in section["items"]] == [
        "Reported harmful",
        "Reported harmful",
        "Reported harmful",
        "Relied on by runs graded fail",
    ]
    hidden, first, nulled, _ = section["items"]
    # A high-sensitivity fact is listed, and no hash of it is cited: it names no write.
    assert (hidden["memory_id"], hidden["apply"]) == (secret["memory_id"], None)
    assert first["apply"]["args"] == {
        "org": space.org,
        "memory_id": harmed["memory_id"],
        "if_match_sha256": harmed["content_sha256"],
    }
    for item in section["items"][1:]:
        apply = item["apply"]
        assert (apply["op"], apply["via"], apply["args_complete"], apply["required_role"]) == (
            "memory.update_by_id",
            "op",
            False,
            "writer",
        )
        # The guard is the hash a read of the fact serves now.
        served = await space.served_hash(item["memory_key"])
        assert apply["args"]["if_match_sha256"] == served != ""

    # The command line prints the same findings, one line each, and no write argument.
    monkeypatch.setenv("LOOM_API_KEY", space.admin)
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    from loom import cli

    argv = ["curator", "status", "--namespace", space.ns, "--org", space.org]
    code = await asyncio.to_thread(cli.main, [*argv, "--server", control_plane_url], "loom")
    printed = capsys.readouterr()
    assert code == 0, printed.err
    assert printed.out.split("\n") == [
        # The state leads: this namespace set no curator mode.
        "curator: off; no scheduled pass reads this namespace, and the findings are computed on every call",
        "proposals: 0 pending, oldest 0 days; 0 filed and 0 decided in the last 7 days",
        # No decision in 30 days, and no stored opinion a decision could go against.
        "  decided: 0 accepted, 0 rejected in the last 7 days; 0 accepted, 0 rejected in the last 30 days",
        "flagged: 4",
        "  Reported harmful (3): door-code  no guarded write",
        "  Reported harmful (2): refund-window  fix with memory.update_by_id",
        "  Reported harmful (1): plan-terms  fix with memory.update_by_id",
        "  Relied on by runs graded fail (1): retry-policy  fix with memory.update_by_id",
        "stale: 0",
        "primer: guide 0 of 200 tokens; 0 pinned, 0 of 500 tokens",
        "pin: 0",
        "unpin: 0",
        # Nothing is under stewardship here and no reminder inbox is named.
        "stewardship: nothing waits",
        "reminders: off",
        # The command carries the session options this run was given.
        f"`loom curator status --namespace {space.ns} --json --org {space.org} "
        f"--server {control_plane_url}` prints each write's arguments.",
        "",
    ]
    assert harmed["content_sha256"] not in printed.out

    # A writer runs the named write with their own value added; it is refused once the
    # fact is no longer the one the report read.
    revised = await space.call(
        "memory.update_by_id",
        {**first["apply"]["args"], "value": "Refunds are accepted for 14 days."},
        token=space.writer,
    )
    assert revised["updated"] is True
    late = await space.call(
        "memory.update_by_id",
        {**first["apply"]["args"], "value": "Refunds are accepted for 60 days."},
        token=space.writer,
        expect=409,
    )
    assert late["detail"]["code"] == "PRECONDITION_FAILED", late
    got = await space.call("memory.get", {"agent": "bot", "memory_key": "refund-window"})
    assert got["value"] == "Refunds are accepted for 14 days."
    # The write named for the object with a null field runs too.
    priced = await space.call(
        "memory.update_by_id",
        {**nulled["apply"]["args"], "value": {"plan": "base", "discount": 10}},
        token=space.writer,
    )
    assert priced["updated"] is True
    # The harm report belongs to the fact, not to one version of it: the revised fact
    # stays listed, and its write is guarded by the hash of what it says now.
    again = (await space.status("flagged"))["flagged"]["items"][1]
    assert (again["memory_key"], again["apply"]["args"]["if_match_sha256"]) == (
        "refund-window",
        revised["content_sha256"],
    )


async def test_a_fact_with_a_stale_link_or_the_source_changed_tag_is_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_curator import CuratorStatusInput
    from server.memory.app.code_link_reads import inputs_now
    from server.memory.app.curator_status import handle_curator_status
    from server.memory.app.write import handle_memory_set
    from server.memory.domain.decision_schema import SOURCE_CHANGED_TAG
    from server.memory.store import code_links
    from server.operations.base import Role
    from server.settings import settings

    await get_client().connect()
    org, tag = unique_org("curator"), os.urandom(3).hex()
    code_ns, ns = f"code-widgets-{tag}", f"agent-notes-{tag}"
    remote = "https://github.com/acme/widgets.git"
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    set_registry_repos(
        [
            RepoConfig(
                org=org,
                namespace=code_ns,
                repo="acme/widgets",
                git_dir="",
                git_remote=remote,
                git_branch="main",
                path_prefixes=("",),
                github_token="",
                source="registry",
            )
        ],
        frozenset(),
    )

    async def remember(key: str, value: str, tags: list[str]) -> Any:
        return await handle_memory_set(
            MemorySetInput(
                org=org, namespace=ns, agent="claude-code", memory_key=key, value=value, tags=tags
            )
        )

    async def stale(namespaces: tuple[str, ...]) -> Any:
        set_current_auth(
            AuthInfo(
                subject="admin@example.com",
                org=org,
                namespaces=namespaces,
                roles=(Role.ADMIN,),
                is_service_account=False,
            )
        )
        try:
            out = await handle_curator_status(
                CuratorStatusInput(org=org, namespace=ns, sections=["stale"])
            )
        finally:
            set_current_auth(None)
        assert (out.proposals, out.flagged) == (None, None)
        return out.stale

    try:
        linked = await remember(
            "reader-rule", "`Reader.read_rows` takes a limit", [repo_tag(remote)]
        )
        tagged = await remember(
            "pricing-table", "The base plan costs 20 a month.", [SOURCE_CHANGED_TAG]
        )
        await remember("office-hours", "Support answers from nine to five.", [])
        # The link the link pass leaves once the definition's body changed.
        (head,) = await code_links.memory_heads(org, [linked.memory_id])
        await get_client().insert(
            code_links.TABLE,
            [
                dict(
                    code_links.link_row(
                        org=org,
                        code_namespace=code_ns,
                        path="src/reader.py",
                        qualified_name="Reader.read_rows",
                        namespace=ns,
                        memory_id=linked.memory_id,
                        memory_key="reader-rule",
                        agent="claude-code",
                        inputs_hash=inputs_now(org, head),
                        state="changed",
                    )
                )
            ],
        )

        section = await stale((ns, code_ns))
        assert section.unavailable == ""
        assert [(i.memory_key, i.code, i.title, i.ref) for i in section.items] == [
            ("reader-rule", "stale_link", "Linked code changed", "src/reader.py::Reader.read_rows"),
            ("pricing-table", "source_changed", "Source document changed", ""),
        ]
        by_key = {i.memory_key: i for i in section.items}
        for key, written in (("reader-rule", linked), ("pricing-table", tagged)):
            apply = by_key[key].apply
            assert apply is not None and apply.op == "memory.update_by_id"
            assert apply.args == {
                "org": org,
                "memory_id": written.memory_id,
                "if_match_sha256": written.content_sha256,
            }
        # A link into a repository the caller may not read is not listed.
        assert [i.memory_key for i in (await stale((ns,))).items] == ["pricing-table"]
    finally:
        set_registry_repos([], frozenset())


async def test_a_fact_served_on_three_days_is_a_pin_candidate_and_its_apply_pins_it(
    space: _Namespace, ch_client: Any
) -> None:
    await space.call("namespace.register", {"owner_email": "owner@example.com"})
    often = await space.remember("deploy-checklist", "Run the smoke test before every deploy.")
    twice = await space.remember("lunch-menu", "The canteen serves soup on Mondays.")
    pinned = await space.pin("on-call", "The on-call engineer carries the pager.")
    draft = await space.remember("draft-rule", "Deploys wait for a second review.", proposed=True)
    assert draft["status"] == "proposed"
    space.serve(ch_client, often, 1, 2, 3)
    space.serve(ch_client, twice, 1, 2)
    # Served more often than the candidate: a pin and a proposal are not listed.
    space.serve(ch_client, pinned, 0, 1, 2, 3)
    space.serve(ch_client, draft, 1, 2, 3, 4)

    section = (await space.status("pin"))["pin"]
    assert _listed(section) == [("deploy-checklist", "served_often", 3)]
    (item,) = section["items"]
    apply = item["apply"]
    assert "the person who pins" in item["title"]
    assert (apply["op"], apply["via"], apply["args_complete"], apply["required_role"]) == (
        "memory.pin",
        "op",
        False,
        "writer",
    )
    assert apply["args"] == {
        **space.row("deploy-checklist"),
        "if_match_sha256": often["content_sha256"],
    }

    # A writer reads the fact and sends its value back with the named arguments.
    got = await space.call("memory.get", {"agent": "bot", "memory_key": "deploy-checklist"})
    done = await space.call(
        "memory.pin", {**apply["args"], "value": got["value"]}, token=space.writer
    )
    assert done["pinned"] is True and done["memory_id"] == often["memory_id"]
    after = await space.status("pin", "primer")
    assert after["pin"] == NO_FINDINGS
    assert (after["primer"]["pinned"], after["primer"]["over"]) == (2, False)
    assert 0 < after["primer"]["pinned_tokens"] < 40
    # The same arguments after the fact changed: the pin is refused, not written over it.
    await space.pin("deploy-checklist", "Run the smoke test and the load test.")
    late = await space.call(
        "memory.pin", {**apply["args"], "value": got["value"]}, token=space.writer, expect=409
    )
    assert late["detail"]["code"] == "PRECONDITION_FAILED", late

    # The guide spends its own budget, and a long one is over it.
    saved = await space.call(
        "namespace.guide_set",
        {"content": "Keys name the team, then the topic. " * 30, "expected_revision": 0},
    )
    assert saved["written"] is True
    primer = (await space.status("primer"))["primer"]
    assert primer["guide_tokens"] > primer["guide_budget_tokens"] == 200
    assert (primer["over"], primer["unavailable"]) == (True, "")


async def test_many_agents_on_one_day_do_not_make_a_candidate(
    space: _Namespace, ch_client: Any
) -> None:
    fact = await space.remember("standup-time", "Standup starts at ten.")
    # Five agent labels read it on one day, and one on another: two days.
    space.serve(ch_client, fact, 1, agents=tuple(f"bot-{i}" for i in range(5)))
    space.serve(ch_client, fact, 2)
    assert (await space.status("pin"))["pin"] == NO_FINDINGS
    # A third day makes it a candidate, counted in days and not in labels.
    space.serve(ch_client, fact, 3, agents=("bot-0", "bot-1"))
    assert _listed((await space.status("pin"))["pin"]) == [("standup-time", "served_often", 3)]
    # A day before the window does not count: seven days ago is outside it.
    old = await space.remember("retro-day", "The retro is on Friday.")
    space.serve(ch_client, old, 1, 2, 7)
    assert _listed((await space.status("pin"))["pin"]) == [("standup-time", "served_often", 3)]


READERS = ("ann", "ben", "cho", "dee")


async def test_a_fact_one_user_read_on_three_days_is_a_candidate_with_one_reader(
    space: _Namespace, ch_client: Any
) -> None:
    fact = await space.remember("deploy-checklist", "Run the smoke test before every deploy.")
    space.serve(ch_client, fact, 0, 1, 2)
    space.read(ch_client, "deploy-checklist", "sa:helper", 0, 1, 2, user="ann", session="s-1")
    assert await space.pinnable() == [("deploy-checklist", 3, 1, 1)]


async def test_a_fact_four_users_read_once_on_one_day_is_a_candidate_with_four_readers(
    space: _Namespace,
) -> None:
    """Four people who each needed the fact once make it a candidate on the day they
    read it, through the reads themselves: no row is planted. Each asks for a context
    pack, the recall read that names the session it reads for; a search's `session_id`
    is a filter, which a fact filed under no session does not pass."""
    value = "The release train leaves on Tuesday at noon."
    fact = await space.remember("release-train", value)
    for who in READERS:
        token = space.token("viewer", subject=who)
        body = {"agent": "bot", "session_id": f"session-of-{who}", "query": value}

        async def found(token: str = token, body: dict[str, Any] = body) -> bool:
            return value in (await space.call("context.pack", body, token=token))["rendered"]

        await eventually(found, description=f"{who}'s pack prints the fact")

    async def counted() -> bool:
        # A receipt and a served day are written after the answer.
        return await space.pinnable() == [("release-train", 1, 4, 4)]

    await eventually(counted, description="the four readers and their day are counted")
    (item,) = (await space.status("pin"))["pin"]["items"]
    apply = item["apply"]
    assert apply["op"] == "memory.pin"
    assert apply["args"] == {
        **space.row("release-train"),
        "if_match_sha256": fact["content_sha256"],
    }
    done = await space.call("memory.pin", {**apply["args"], "value": value}, token=space.writer)
    assert done["pinned"] is True and done["memory_id"] == fact["memory_id"]
    assert await space.pinnable() == []


async def test_a_fact_one_user_read_once_is_not_listed(space: _Namespace, ch_client: Any) -> None:
    fact = await space.remember("lunch-menu", "The canteen serves soup on Mondays.")
    space.serve(ch_client, fact, 0)
    space.read(ch_client, "lunch-menu", "ann", 0, session="s-1")
    # Two readers on two days reach neither rule.
    other = await space.remember("parking", "Visitors park behind the building.")
    space.serve(ch_client, other, 0, 1)
    space.read(ch_client, "parking", "ann", 0)
    space.read(ch_client, "parking", "ben", 1)
    assert await space.pinnable() == []


async def test_a_key_held_by_several_users_rows_does_not_qualify_by_breadth(
    space: _Namespace, ch_client: Any
) -> None:
    """A receipt names a key, and each user who wrote under it holds a fact of their
    own: four readers of the key are not four readers of either."""
    for user in ("ann", "ben"):
        await space.remember("editor", f"{user} edits in a terminal.", user_id=user)
    await space.remember("build-cache", "The build cache is cleared on Sundays.")
    for who in READERS:
        space.read(ch_client, "editor", who, 0, session=f"s-{who}")
        space.read(ch_client, "build-cache", who, 0, session=f"s-{who}")
    # The key one row holds is listed, so the readers were counted.
    assert await space.pinnable() == [("build-cache", 0, 4, 4)]


async def test_a_day_candidate_on_a_key_several_rows_hold_has_null_readers(
    space: _Namespace, ch_client: Any
) -> None:
    served = await space.remember("editor", "ann edits in a terminal.", user_id="ann")
    await space.remember("editor", "ben edits in a terminal.", user_id="ben")
    space.serve(ch_client, served, 0, 1, 2)
    for who in READERS:
        space.read(ch_client, "editor", who, 0, session=f"s-{who}")
    assert await space.pinnable() == [("editor", 3, None, None)]
    # The one row of the key that was served on three days, and not the other.
    section = (await space.status("pin"))["pin"]
    assert [i["memory_id"] for i in section["items"]] == [served["memory_id"]]


async def test_a_pinned_fact_is_no_candidate_by_breadth(space: _Namespace, ch_client: Any) -> None:
    await space.pin("on-call", "The on-call engineer carries the pager.")
    await space.remember("draft-rule", "Deploys wait for a second review.", proposed=True)
    await space.remember("handover", "The handover is written before five.")
    for who in READERS:
        for key in ("on-call", "draft-rule", "handover"):
            space.read(ch_client, key, who, 0)
    # A pin and a proposal have the readers the candidate has.
    assert await space.pinnable() == [("handover", 0, 4, 0)]


async def test_three_people_who_open_a_fact_by_key_do_not_make_it_a_candidate(
    space: _Namespace, ch_client: Any
) -> None:
    await space.remember("door-hours", "The side door is open from eight to six.")
    people = READERS[:3]
    for who in people:
        got = await space.call(
            "memory.get",
            {"agent": "bot", "memory_key": "door-hours"},
            token=space.token("viewer", subject=who),
        )
        assert got["found"] is True

    async def receipted() -> bool:
        return space.receipts(ch_client, "door-hours", operation="memory.get") >= set(people)

    await eventually(receipted, description="the three lookups are receipted")
    assert await space.pinnable() == []


async def test_three_people_who_search_from_the_dashboard_do_not_make_it_a_candidate(
    space: _Namespace, ch_client: Any
) -> None:
    value = "Expense reports are due on the fifth."
    await space.remember("expense-day", value)
    people = READERS[:3]
    for who in people:
        token = space.token("viewer", subject=who)
        # The dashboard names itself on every op it sends.
        body = {"agent": "bot", "query": value, "consumer": "loom-ui"}

        async def found(token: str = token, body: dict[str, Any] = body) -> bool:
            hits = (await space.call("memory.search", body, token=token))["results"]
            return "expense-day" in {h["memory_key"] for h in hits}

        await eventually(found, description=f"{who}'s search returns the fact")

    async def receipted() -> bool:
        looked = space.receipts(
            ch_client, "expense-day", operation="memory.search", consumer="loom-ui"
        )
        return looked >= set(people)

    await eventually(receipted, description="the three looks are receipted")
    assert await space.pinnable() == []


@pytest.mark.slow
async def test_an_erased_readers_receipts_leave_the_count(
    space: _Namespace, ch_client: Any, mint_test_token: Any
) -> None:
    await space.remember("escalation-path", "Escalations go to the duty manager.")
    users = [f"{who}-{uuid.uuid4().hex[:6]}" for who in READERS[:3]]
    for user in users:
        space.read(ch_client, "escalation-path", "sa:desk", 0, user=user, session=f"s-{user}")
    assert await space.pinnable() == [("escalation-path", 0, 3, 3)]

    org_admin = mint_test_token(
        org=space.org, namespaces=["*"], roles=["org_admin", "admin", "writer"]
    )

    async def erased() -> bool:
        """One run of the user's erasure: whether it completed."""
        r = await space.client.post(
            "/v1/erasure.request",
            json={
                "org": space.org,
                "scope_type": "user_id",
                "scope_value": users[0],
                "requester": "ops@example.com",
            },
            headers={"Authorization": f"Bearer {org_admin}"},
            timeout=None,
        )
        assert r.status_code == 200, r.text[:400]
        return r.json()["status"] == "completed"

    await eventually(erased, max_wait=60.0, interval=1.0, description="the erasure completes")
    assert space.receipts(ch_client, "escalation-path", user_id=users[0]) == set()
    assert await space.pinnable() == []


async def test_a_pinned_fact_unused_for_thirty_days_is_an_unpin_candidate(
    space: _Namespace, ch_client: Any
) -> None:
    idle = await space.pin("old-banner", "The spring sale banner is live.")
    busy = await space.pin("on-call", "The on-call engineer carries the pager.")
    lapsed = await space.pin("holiday-hours", "Support is closed on public holidays.")
    await space.remember("office-hours", "Support answers from nine to five.")
    # No fact of the namespace has a `used` label: a pin without one is not known unused.
    quiet = await space.status("unpin", "primer")
    assert quiet["unpin"] == {**NO_FINDINGS, "unavailable": "no_usage_labels"}
    assert (quiet["primer"]["pinned"], quiet["primer"]["unavailable"]) == (3, "")

    space.label_used(ch_client, busy, 3)
    space.label_used(ch_client, lapsed, 40)
    section = (await space.status("unpin"))["unpin"]
    # In key order: the pin last labelled before the window, and the one never labelled.
    assert _listed(section) == [("holiday-hours", "unused_pin", 0), ("old-banner", "unused_pin", 0)]
    by_key = {i["memory_key"]: i["apply"] for i in section["items"]}
    assert by_key["old-banner"] == {
        "op": "memory.unpin",
        "via": "op",
        "args": space.row("old-banner"),
        "args_complete": True,
        "required_role": "admin",
        "guard": by_key["holiday-hours"]["guard"],
    }

    # Lifting a pin is an admin's write, and the named arguments are all it needs.
    await space.call("memory.unpin", by_key["old-banner"]["args"], token=space.writer, expect=403)
    lifted = await space.call("memory.unpin", by_key["old-banner"]["args"])
    assert (lifted["unpinned"], lifted["memory_id"]) == (True, idle["memory_id"])
    after = await space.status("unpin", "primer")
    assert _listed(after["unpin"]) == [("holiday-hours", "unused_pin", 0)]
    assert after["primer"]["pinned"] == 2


async def test_a_pin_outside_ascii_spends_the_tokens_of_its_text(space: _Namespace) -> None:
    """The startup context prints a pin's text and budgets its characters. Stored, the
    text is JSON, where each Cyrillic letter is six bytes."""
    plain = "The on-call engineer carries the pager."
    cyrillic = "Поддержка отвечает с девяти до пяти."
    await space.pin("on-call", plain)
    await space.pin("support-hours", cyrillic)
    primer = (await space.status("primer"))["primer"]
    assert (primer["pinned"], primer["unavailable"]) == (2, "")
    assert primer["pinned_tokens"] == len(plain) // 4 + len(cyrillic) // 4
    # The text the estimate counts is the text a session starts with.
    pack = await space.call(
        "context.pack", {"agent": "bot", "mode": "startup", "only_sections": ["memories"]}
    )
    assert plain in pack["sections"]["memories"] and cyrillic in pack["sections"]["memories"]


async def test_a_report_on_a_shared_memory_is_flagged_until_it_is_resolved(
    space: _Namespace, mint_test_token: Any
) -> None:
    """Fails when an accepted fact with an open `incorrect` report is not listed under
    `flagged` with the report's id and one report, when a report filed in another
    namespace or another org is counted, or when the fact stays listed, or the report
    counted, after the report is resolved."""
    key = "refund-window"
    fact = await space.remember(key, "Refunds are accepted for 14 days.")
    report = {
        "agent": "bot",
        "kind": "incorrect",
        "target_kind": "memory",
        "target_key": key,
        "problem": "The window is 30 days since March.",
    }
    filed = await space.call("knowledge.reports.submit", report, token=space.writer)
    report_id = filed["report_id"]

    async def flagged() -> dict[str, Any]:
        return dict((await space.status("flagged"))["flagged"])

    listed = await flagged()
    (item,) = listed["items"]
    assert (item["memory_id"], item["memory_key"]) == (fact["memory_id"], key)
    assert (item["code"], item["title"]) == ("problem_reported", "Reported incorrect or outdated")
    assert (item["count"], item["ref"]) == (1, report_id)
    assert item["apply"]["op"] == "memory.update_by_id"
    assert item["apply"]["args"]["if_match_sha256"] == await space.served_hash(key)
    filed_at = listed["reports"]["oldest_at"]
    assert filed_at is not None and filed_at.endswith("Z")
    assert listed["reports"] == {**NO_REPORTS, "incorrect": 1, "oldest_at": filed_at}
    assert "30 days" not in str(listed)

    # The same report in a second namespace of the org, and in a second org.
    elsewhere = {"namespace": f"{space.ns}-other"}
    there = space.token("admin", namespace=elsewhere["namespace"])
    await space.call(
        "memory.set", {**space.row(key), **elsewhere, "value": "14 days."}, token=there
    )
    await space.call("knowledge.reports.submit", {**report, **elsewhere}, token=there)
    abroad = _Namespace(space.client, mint_test_token)
    await abroad.remember(key, "Refunds are accepted for 14 days.")
    await abroad.call("knowledge.reports.submit", report)
    again = await flagged()
    assert [(i["count"], i["ref"]) for i in again["items"]] == [(1, report_id)]
    assert (again["reports"]["incorrect"], again["reports"]["oldest_at"]) == (1, filed_at)

    # A person below a namespace admin reads neither the fact's report nor the counts.
    await space.call("curator.status", token=space.token("viewer"), expect=403)

    # The fact is corrected and the report resolved with the revision that fixed it.
    await space.remember(key, "Refunds are accepted for 30 days.")
    corrected = await space.call("memory.get", {"agent": "bot", "memory_key": key})
    resolved = await space.call(
        "knowledge.reports.update",
        {
            "report_id": report_id,
            "action": "resolve",
            "resolution_revision": str(corrected["version"]),
        },
    )
    assert resolved["state"] == "resolved", resolved
    assert await flagged() == NO_FLAGGED


async def test_a_reported_document_is_listed_only_while_the_namespace_holds_it(
    space: _Namespace, ch_client: Any
) -> None:
    """Fails when a document the namespace holds, deleted or not, is not listed with its
    open `incorrect` and `outdated` reports, or when the address of a mirrored copy or of a
    document the namespace never held is in the answer or is not counted as not listed, or
    when an open removal request is not counted apart from them."""
    held, never_held, mirrored = "wiki://runbook", "wiki://never-held", "drive://plan"
    await space.call("knowledge.add", {"source_uri": held, "content": "Restart the worker."})
    copy = f"acl-0123456789abcdef01234567/{uuid.uuid4()}"
    filed = datetime.now(UTC).replace(tzinfo=None)
    await _knowledge_reports.insert(
        ch_client,
        *(
            {
                "org": space.org,
                "namespace": space.ns,
                "report_id": report_id,
                "version": 1,
                "kind": kind,
                "state": "open",
                "target_kind": "document",
                "target_key": address,
                "target_copy": at_copy,
                "problem": "The steps changed.",
                "reporter": reporter,
                "created_at": filed + timedelta(seconds=n),
            }
            for n, (report_id, kind, address, at_copy, reporter) in enumerate(
                [
                    ("rep-own-1", "outdated", held, "", "human:ann"),
                    ("rep-own-2", "incorrect", held, "", "human:bea"),
                    ("rep-gone", "incorrect", never_held, "", "human:ann"),
                    ("rep-copy", "incorrect", mirrored, copy, "human:ann"),
                    ("rep-remove", "remove", held, "", "human:cy"),
                ]
            )
        ),
    )
    for _ in range(2):
        flagged = (await space.status("flagged"))["flagged"]
        assert flagged["items"] == []
        reports = flagged["reports"]
        assert reports["documents"] == [{"source_uri": held, "count": 2, "ref": "rep-own-2"}]
        counts = {k: reports[k] for k in ("incorrect", "outdated", "remove", "not_listed")}
        assert counts == {"incorrect": 3, "outdated": 1, "remove": 1, "not_listed": 2}
        served = str(flagged)
        assert not [
            kept for kept in (never_held, mirrored, copy, "steps changed") if kept in served
        ]
        # A deleted document is still one the namespace holds.
        await space.call("knowledge.delete", {"source_uri": held})


async def test_an_empty_namespace_answers_zeros(space: _Namespace) -> None:
    out = await space.status()
    # What the curator needs is listed in every mode, each entry once: the namespace set
    # no mode and has no guide. The deployment's entries are the server's own.
    setup = {entry["code"]: entry for entry in out.pop("setup")}
    assert list(setup) == [
        "deployment_on",
        "fleet_ready",
        "mode",
        "restricted_serve",
        "provider",
        "model_on",
        "under_cap",
        "guide",
        "gaps_on",
        "capture_on",
        "shared_documents",
        "under_draft_cap",
    ]
    assert [setup[code]["met"] for code in ("mode", "guide", "under_cap")] == [False, False, True]
    # The namespace holds no document and has no draft waiting.
    assert [setup[code]["met"] for code in ("shared_documents", "under_draft_cap")] == [
        False,
        True,
    ]
    # It mirrors no source, so the answer sends no note on which searches count.
    assert (out.pop("mirrored_source"), out.pop("mirrored_source_note")) == (False, "")
    assert all(
        entry["title"]
        and entry["needed_for"] in ("pass", "opinions", "drafts", "repeated_questions")
        and entry["changed_by"]
        for entry in setup.values()
    )
    # Nothing was spent, and the curator's cap is within the namespace's.
    budget = out.pop("budget")
    assert (budget["unavailable"], budget["spent_24h_usd"], budget["curator_spent_24h_usd"]) == (
        "",
        0.0,
        0.0,
    )
    assert 0.0 <= budget["curator_cap_usd"] <= budget["cap_usd"]
    assert out == {
        # No curator mode is set: no pass runs, none is due and none has run.
        "mode": "off",
        "state": "off",
        "next_due_at": None,
        "last_pass": None,
        "proposals": NO_PROPOSALS,
        "flagged": NO_FLAGGED,
        "stale": NO_FINDINGS,
        "primer": NO_PRIMER,
        "pin": NO_FINDINGS,
        "unpin": NO_FINDINGS,
        # No opinion is served, none is withheld and no request for opinions is stored.
        "opinions": {"items": [], "withheld": [], "unavailable": "", "request": None},
        "stewardship": NO_STEWARDSHIP,
        "drafts": NO_DRAFTS,
    }
    # Two sections at the smallest limit: empty lists, and no proposal count.
    one = await space.status("flagged", "stale", limit=1)
    assert (one["proposals"], one["flagged"], one["stale"]) == (None, NO_FLAGGED, NO_FINDINGS)
    assert (one["primer"], one["pin"], one["unpin"]) == (None, None, None)
    # The budget is a section, left out like any other; the list of what the curator
    # needs comes with every answer.
    assert one["budget"] is None and len(one["setup"]) == len(setup)


# ---- decisions: the proposals and the drafted answers decided in 7 and 30 days -------

COMMAND = "loom curator status"


def _person(space: _Namespace, name: str) -> str:
    """The token of a person who administers the namespace."""
    return space.token("admin", subject=name, is_service_account=False)


def _decision_counts(section: dict[str, Any]) -> tuple[int, int, int, int]:
    return (
        section["accepted_7d"],
        section["rejected_7d"],
        section["accepted_30d"],
        section["rejected_30d"],
    )


async def test_two_accepts_and_three_rejects_read_2_3_and_5(space: _Namespace) -> None:
    """Fails when the answer does not read two accepted, three rejected and five
    decided over 7 days with the same two counts over 30, or when `loom curator status`
    does not print them."""
    await space.call("namespace.register", {"owner_email": "owner@example.com"})
    hashes: dict[str, str] = {}
    for i in range(5):
        filed = await space.remember(
            f"lesson-{i}", f"A lesson a run drew, the one numbered {i}.", proposed=True
        )
        hashes[f"lesson-{i}"] = filed["content_sha256"]
    # A person who administers the namespace and proposed none of the five.
    rita = _person(space, "rita")
    for decision, keys in (
        ("accept", ["lesson-0", "lesson-1"]),
        ("reject", ["lesson-2", "lesson-3", "lesson-4"]),
    ):
        decided = await space.call(
            "memory.proposal_decide",
            {
                "decision": decision,
                "memory_keys": keys,
                "approved_sha256": {key: hashes[key] for key in keys},
                "reason": "read against the handbook",
            },
            token=rita,
        )
        assert decided["decided"] == len(keys), decided

    want = {
        **NO_PROPOSALS,
        "filed_7d": 5,
        "decided_7d": 5,
        "accepted_7d": 2,
        "rejected_7d": 3,
        "accepted_30d": 2,
        "rejected_30d": 3,
    }

    async def counted() -> dict[str, Any] | None:
        # The audit rows land after the decision's write.
        answer = await space.status("proposals")
        return answer if answer["proposals"] == want else None

    answer = await eventually(counted, description="two accepted and three rejected")
    printed = cli_curator.render(answer, COMMAND, space.ns).splitlines()
    assert (
        "  decided: 2 accepted, 3 rejected in the last 7 days; "
        "2 accepted, 3 rejected in the last 30 days"
    ) in printed, printed


_DECISIONS = 10_000
_RANGE_ROWS = 100
_ROW_OPINIONS = 20
_TIMED_CALLS = 20


def _stored_opinions(ids: list[str], first: int) -> str:
    """The metadata of a pass row or a request row that holds one opinion on each of
    `ids`, the proposals numbered from `first`: an even one does not fit, an odd one
    fits. Each proposal's content hash is its number."""
    return json.dumps(
        {
            "mode": "assist",
            "outcome": "ok",
            "prompt_version": 1,
            "opinions": [
                {
                    "memory_id": memory_id,
                    "hash_prefix": hash_prefix(f"{n:064x}"),
                    "verdict": "fits" if n % 2 else "does_not_fit",
                    "reason": "in_scope" if n % 2 else "not_durable",
                    "guide_revision": 1,
                }
                for n, memory_id in enumerate(ids, start=first)
            ],
        }
    )


def _plant_lookback(ch: Any, space: _Namespace, ids: list[str], newest_s: int) -> None:
    """Plant as many pass rows and request rows as each range of the lookback reads,
    a second apart and the passes a day after the requests, the newest pass at
    `newest_s`. Together they hold one opinion on each of `ids`."""
    rows = []
    for k in range(2 * _RANGE_ROWS):
        requested, at = k >= _RANGE_ROWS, newest_s - k % _RANGE_ROWS
        at -= 86400 if requested else 0
        rows.append(
            [
                space.org,
                space.ns,
                PASS_AGENT,
                request_run_id(at) if requested else pass_run_id(at),
                REQUEST_GOAL if requested else PASS_GOAL,
                "completed",
                datetime.fromtimestamp(at, UTC),
                _stored_opinions(
                    ids[k * _ROW_OPINIONS : (k + 1) * _ROW_OPINIONS], k * _ROW_OPINIONS
                ),
                PASS_VERSION_BASE,
            ]
        )
    ch.insert(
        "loom.agent_runs",
        rows,
        column_names=[
            "org",
            "namespace",
            "agent",
            "run_id",
            "goal",
            "status",
            "started_at",
            "metadata",
            "version",
        ],
    )


async def test_a_month_of_10_000_decisions_is_counted_inside_the_budget(
    space: _Namespace, ch_client: Any
) -> None:
    """10,000 decisions of the last 30 days in a namespace whose lookback holds 100
    rows in each range, 4,000 of them by people on proposals a row holds an opinion on.
    Fails when a count is wrong: a decision by the review policy or a service account
    counted against an opinion, a decision of the earlier weeks in a 7-day count. Fails
    when `curator.status` is over its budget at the 95th percentile of 20 calls."""
    # The same call while the namespace is empty: what the rows below add to it.
    empty = []
    for _ in range(_TIMED_CALLS):
        started = time.perf_counter()
        await space.status("proposals")
        empty.append(time.perf_counter() - started)
    judged = [str(uuid.uuid4()) for _ in range(2 * _RANGE_ROWS * _ROW_OPINIONS)]
    now = int(time.time())
    newest = now - 40 * 86400
    _plant_lookback(ch_client, space, judged, newest)

    # Each decision as its event, its actor and the number of the proposal it decides;
    # -1 is a proposal no row holds an opinion on.
    decisions: list[tuple[str, str, int]] = []
    for n in range(len(judged)):
        # A person accepts the proposals numbered 0 and 1 of every four and rejects 2
        # and 3: against the opinion on the one numbered 0 (it does not fit) and on the
        # one numbered 3 (it fits).
        decisions.append(("accept" if n % 4 < 2 else "reject", "human:rita", n))
    # The review policy rejects proposals the model said fit.
    decisions += [("reject", "process:proposal_policy", 2 * (i % 2000) + 1) for i in range(3000)]
    # A service account accepts proposals the model said do not fit.
    decisions += [("accept", "process:release-bot", 2 * (i % 2000)) for i in range(2000)]
    decisions += [("accept", "human:rita", -1) for _ in range(1000)]
    assert len(decisions) == _DECISIONS
    random.Random(7).shuffle(decisions)
    # The first 3,000 are of the last 6 days and the rest of days 8 to 29: none is so
    # close to the edge of a window that the time of the call decides it.
    recent = 3000
    ages = [3600 + i * (5 * 86400 // recent) for i in range(recent)] + [
        8 * 86400 + i * (21 * 86400 // (_DECISIONS - recent)) for i in range(_DECISIONS - recent)
    ]
    ch_client.insert(
        "loom.audit_log",
        [
            [
                datetime.fromtimestamp(now - age, UTC),
                f"memory.proposal_{event}",
                space.org,
                space.ns,
                actor,
                json.dumps(
                    {
                        "memory_key": f"lesson-{n}",
                        "memory_id": judged[n] if n >= 0 else str(uuid.uuid4()),
                        "content_sha256": f"{max(n, 0):064x}",
                        "reason": "",
                    },
                    sort_keys=True,
                ),
                "",
            ]
            for (event, actor, n), age in zip(decisions, ages, strict=True)
        ],
        column_names=["ts", "event_type", "org", "namespace", "actor", "subject", "request_id"],
    )

    def of(event: str, rows: list[tuple[str, str, int]]) -> int:
        return sum(e == event for e, _, _ in rows)

    want = (
        of("accept", decisions[:recent]),
        of("reject", decisions[:recent]),
        of("accept", decisions),
        of("reject", decisions),
    )
    assert want[2:] == (5000, 5000) and 0 < want[0] < recent
    took = []
    for _ in range(_TIMED_CALLS):
        started = time.perf_counter()
        section = (await space.status("proposals"))["proposals"]
        took.append(time.perf_counter() - started)
        assert _decision_counts(section) == want
        assert section["decided_7d"] == recent
        # A quarter of the people's 4,000 decisions accept what does not fit, a quarter
        # reject what fits; the policy's and the service account's are none.
        assert (section["overridden_30d"], section["overridden_unavailable"]) == (2000, "")
        # Both ranges are at their bound: the count is whole from the later of the two
        # oldest rows, the oldest pass.
        since = datetime.fromtimestamp(newest - _RANGE_ROWS + 1, UTC)
        assert section["overridden_since"] == since.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    p95 = sorted(took)[math.ceil(len(took) * 0.95) - 1]
    budget = OP_BUDGETS_P99_MS["curator.status"] * settings.latency_budget_multiplier / 1000
    print(
        f"\ncurator.status, {_DECISIONS} decisions and {2 * _RANGE_ROWS} lookback rows,"
        f" {_TIMED_CALLS} calls: p50 {sorted(took)[len(took) // 2] * 1000:.0f} ms,"
        f" p95 {p95 * 1000:.0f} ms, budget {budget * 1000:.0f} ms;"
        f" an empty namespace p50 {sorted(empty)[len(empty) // 2] * 1000:.0f} ms"
    )
    assert p95 <= budget, f"p95 {p95 * 1000:.0f} ms, budget {budget * 1000:.0f} ms"


async def _review(space: _Namespace, token: str, cid: str, **body: Any) -> httpx.Response:
    """One `learnings.review` of the pending draft `cid` with the hash the list serves
    for it, past the pace of the test's calls."""
    listed = await space.call("learnings.list", {"status": "pending"}, token=token)
    (entry,) = [r for r in listed["rows"] if r["candidate_id"] == cid]
    review = {
        **space.scope,
        "candidate_id": cid,
        "approved_sha256": entry["content_sha256"],
        **body,
    }
    return await past_rate_limit(
        lambda: space.client.post(
            "/v1/learnings.review", json=review, headers={"Authorization": f"Bearer {token}"}
        )
    )


def _draft_counts(section: dict[str, Any]) -> tuple[int, int, int]:
    return section["accepted_30d"], section["rejected_30d"], section["rewritten_30d"]


async def _drafts_read(space: _Namespace, want: tuple[int, int, int]) -> dict[str, Any]:
    """The answer once its `drafts` section counts `want` accepted, rejected and
    rewritten."""

    async def counted() -> dict[str, Any] | None:
        answer = await space.status("drafts")
        return answer if _draft_counts(answer["drafts"]) == want else None

    return await eventually(counted, max_wait=120.0, description=f"draft decisions {want}")


def _draft(ch: Any, space: _Namespace, name: str) -> str:
    """One pending draft of the namespace, with a key and a text of its own."""
    return _seed(
        ch,
        space.org,
        space.ns,
        key=f"curator/gap/{name}",
        value=f"Returns of {name} items are accepted within 30 days of delivery.",
    )


REWRITE = "A return is accepted for thirty days after the day of delivery."


async def test_one_accepted_one_rejected_and_one_rewritten_draft_read_1_1_and_1(
    space: _Namespace, ch_client: Any
) -> None:
    """Fails when a draft a person accepted, one they rejected and one they rewrote do
    not read 1, 1 and 1, or when `loom curator status` does not print them."""
    alice = _person(space, "alice")
    assert (await space.status("drafts"))["drafts"] == NO_DRAFTS
    for name, body in (
        ("boxed", {"decision": "promote"}),
        ("opened", {"decision": "reject", "reason": "The handbook says otherwise."}),
        ("worn", {"decision": "rewrite", "value": REWRITE}),
    ):
        done = await _review(space, alice, _draft(ch_client, space, name), **body)
        assert done.status_code == 200, done.text

    answer = await _drafts_read(space, (1, 1, 1))
    assert answer["drafts"] == {
        **NO_DRAFTS,
        "accepted_30d": 1,
        "rejected_30d": 1,
        "rewritten_30d": 1,
    }
    printed = cli_curator.render(answer, COMMAND, space.ns).splitlines()
    at = printed.index("drafts: 0 of 20 waiting for review")
    assert printed[at + 1] == "  decided: 1 accepted, 1 rejected, 1 rewritten in the last 30 days"


async def test_a_typed_reason_that_begins_rewritten_counts_as_rejected(
    space: _Namespace, ch_client: Any
) -> None:
    """Fails when a rejection whose reason a person typed, "rewritten by hand", reads
    as a rewrite, or when a reason that begins with the marker a rewrite stores is
    accepted by the review and changes a count."""
    alice = _person(space, "alice")
    typed = _draft(ch_client, space, "boxed")
    done = await _review(space, alice, typed, decision="reject", reason="rewritten by hand")
    assert done.status_code == 200, done.text
    assert (await _drafts_read(space, (0, 1, 0)))["drafts"]["open"] == 0

    forged = _draft(ch_client, space, "opened")
    refused = await _review(
        space, alice, forged, decision="reject", reason=f"rewritten:{uuid.uuid4()}"
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "VALIDATION_FAILED"
    section = (await space.status("drafts"))["drafts"]
    # The refused draft still waits, and no count moved.
    assert (section["open"], _draft_counts(section)) == (1, (0, 1, 0))


_DRAFT_REASON = (
    "SELECT decision_reason FROM loom.learnings_queue FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND candidate_id = {cid:UUID}"
)
_FACT_VERSION = (
    "SELECT max(version) FROM loom.memory_versions "
    "WHERE org = {org:String} AND namespace = {ns:String} AND memory_id = {id:UUID}"
)


async def test_a_rewritten_draft_blanked_by_a_redaction_counts_as_rejected(
    space: _Namespace, ch_client: Any
) -> None:
    """Fails when a rewritten draft whose reason a redaction of its fact blanked still
    reads as rewritten, or leaves the counts: without its reason it names no fact."""
    alice = _person(space, "alice")
    cid = _draft(ch_client, space, "boxed")
    done = await _review(space, alice, cid, decision="rewrite", value=REWRITE)
    assert done.status_code == 200, done.text
    memory_id = done.json()["memory_id"]
    await _drafts_read(space, (0, 0, 1))

    # A redaction names a version that is no longer the live head.
    scope = {"org": space.org, "ns": space.ns}
    ((version,),) = ch_client.query(
        _FACT_VERSION, parameters={**scope, "id": memory_id}
    ).result_rows
    await space.call(
        "memory.delete", {"agent": PASS_AGENT, "memory_key": "curator/gap/boxed"}, token=alice
    )
    redacted = await space.call(
        "memory.redact",
        {"memory_id": memory_id, "version": str(version), "reason": "wrong"},
        token=alice,
    )
    assert redacted["redacted"], redacted

    # The scrub is a mutation the redaction does not wait for.
    await _drafts_read(space, (0, 1, 0))
    ((reason,),) = ch_client.query(_DRAFT_REASON, parameters={**scope, "cid": cid}).result_rows
    assert reason == ""


_CANDIDATES = 5_000
_DECIDED_COLUMNS = [
    "candidate_id",
    "org",
    "namespace",
    "memory_key",
    "memory_type",
    "proposed_value",
    "supporter_count",
    "confidence_avg",
    "supporters",
    "status",
    "proposed_at",
    "decided_at",
    "decided_by",
    "decision_reason",
    "version",
    "source_kind",
]


def _decided_candidate(space: _Namespace, n: int, kind: str, status: str, reason: str) -> list[Any]:
    """A candidate of `kind` under a draft's key, decided `n % 29` days ago."""
    return [
        str(uuid.uuid4()),
        space.org,
        space.ns,
        f"curator/gap/question-{n}",
        "semantic",
        json.dumps(f"An answer to the question numbered {n}."),
        3,
        0.0,
        [],
        status,
        _ago(n % 29 + 1),
        _ago(n % 29),
        "human:alice",
        reason,
        2,
        kind,
    ]


async def test_a_namespace_of_5_000_candidates_counts_only_curator_drafts(
    space: _Namespace, ch_client: Any
) -> None:
    """5,000 decided candidates of other kinds beside three decided drafts, a third of
    them accepted, a third rejected and a third rejected with the reason a rewrite
    stores. Fails when a candidate of another kind is counted, or when `curator.status`
    is over its budget at the 95th percentile of 20 calls."""
    decided = (
        ("promoted", ""),
        ("rejected", "Not a lesson."),
        ("rejected", f"{codes.REWRITTEN_PREFIX}{uuid.uuid4()}"),
    )
    rows = [
        _decided_candidate(
            space, n, ("memory_supporters", "definition_draft")[n % 2], *decided[n % 3]
        )
        for n in range(_CANDIDATES)
    ]
    rows += [
        _decided_candidate(space, _CANDIDATES + n, CURATOR_DRAFT_KIND, status, reason)
        for n, (status, reason) in enumerate(decided)
    ]
    ch_client.insert("loom.learnings_queue", rows, column_names=_DECIDED_COLUMNS)

    took = []
    for _ in range(_TIMED_CALLS):
        started = time.perf_counter()
        section = (await space.status("drafts"))["drafts"]
        took.append(time.perf_counter() - started)
        assert section == {**NO_DRAFTS, "accepted_30d": 1, "rejected_30d": 1, "rewritten_30d": 1}
    p95 = sorted(took)[math.ceil(len(took) * 0.95) - 1]
    budget = OP_BUDGETS_P99_MS["curator.status"] * settings.latency_budget_multiplier / 1000
    print(
        f"\ncurator.status, {_CANDIDATES} decided candidates and 3 decided drafts,"
        f" {_TIMED_CALLS} calls: p50 {sorted(took)[len(took) // 2] * 1000:.0f} ms,"
        f" p95 {p95 * 1000:.0f} ms, budget {budget * 1000:.0f} ms"
    )
    assert p95 <= budget, f"p95 {p95 * 1000:.0f} ms, budget {budget * 1000:.0f} ms"
