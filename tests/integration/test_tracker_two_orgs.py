"""Two orgs each read their own tracker source under one name: org A's from the operator's
configuration, org B's registered with `tracker.source.add`. Each reads its own database
through its own credential, in `tracker.item`, `tracker.links`, `tracker.answer` and the
tracker leg of a search, and lists its own source. A namespace of the other org, a token
of one org naming the other, and a token of one org naming no org on the other's
namespace all answer as for a namespace nobody configured."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration._resources import ch_target, unique_org
from tests.integration._tracker_contract_db import TrackerContractDb, _create, _fill, doc_id

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

# A public widgets issue, and the merged pull request whose `fixes` edge closes it, that
# only org B's database holds
ONLY_IN_B, FIX_IN_B = 77, 78
TITLE_IN_B = "Spindle jams in the second record"
NOBODY = "tracker-nobody-configured"


def _add_issue_and_fix(ch_client: Any, database: str) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    issue, fix = f"acme/widgets#{ONLY_IN_B}", f"acme/widgets#{FIX_IN_B}"
    ch_client.insert(
        f"{database}.github_issues",
        [
            [
                doc_id("github_issue", issue),
                issue,
                ONLY_IN_B,
                f"https://example.com/issues/{ONLY_IN_B}",
                TITLE_IN_B,
                "",
                0,
                now,
                now,
            ]
        ],
        column_names=[
            "id",
            "source_id",
            "number",
            "url",
            "title",
            "body",
            "is_private",
            "created_at",
            "updated_at",
        ],
    )
    ch_client.insert(
        f"{database}.github_prs",
        [
            [
                doc_id("github_pr", fix),
                fix,
                FIX_IN_B,
                FIX_IN_B,
                f"https://example.com/pulls/{FIX_IN_B}",
                "Free the spindle",
                0,
                1,
                now,
                now,
                now,
            ]
        ],
        column_names=[
            "id",
            "source_id",
            "number",
            "pr_number",
            "url",
            "title",
            "is_private",
            "is_merged",
            "created_at",
            "updated_at",
            "closed_at",
        ],
    )
    ch_client.insert(
        f"{database}.edges",
        [
            [
                "fixes",
                "github_pr",
                "github_issue",
                doc_id("github_pr", fix),
                doc_id("github_issue", issue),
                now,
            ]
        ],
        column_names=["rel_type", "from_type", "to_type", "from_id", "to_id", "created_at"],
    )


def _timeless(value: Any) -> Any:
    """An answer without the time each section took."""
    if isinstance(value, dict):
        return {k: _timeless(v) for k, v in value.items() if k != "ms"}
    if isinstance(value, list):
        return [_timeless(v) for v in value]
    return value


def _client_queries(ch_client: Any, client: str) -> int:
    """The statements the tracker client named `client` has finished so far."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    return int(
        ch_client.query(
            "SELECT count() FROM system.query_log "
            "WHERE startsWith(http_user_agent, {agent:String}) AND type = 'QueryFinish'",
            parameters={"agent": f"{client} "},
        ).result_rows[0][0]
    )


@pytest.fixture
async def second_org(tracker_contract_db: TrackerContractDb, ch_client: Any) -> Any:
    """Org B registers, under the name of org A's source, a database of its own that holds
    one more public issue and its fix, read through a user of its own."""
    from server.auth.context import set_current_auth
    from server.core.ch import get_client
    from server.tracker.api.models import TrackerSourceAddInput, TrackerSourceNamespaceSpec
    from server.tracker.app import registry_sources
    from server.tracker.app.sources import handle_tracker_source_add

    db = tracker_contract_db
    org = unique_org("tracker-two")
    database, user = f"{db.database}_b", f"{db.user}_b"
    password = secrets.token_hex(24)
    namespace = f"{db.public}-b"
    ch_client.command(f"CREATE DATABASE {database}")
    try:
        _create(ch_client, database)
        _fill(ch_client, database)
        _add_issue_and_fix(ch_client, database)
        ch_client.command(
            f"CREATE USER {user} IDENTIFIED BY {{password:String}} SETTINGS readonly=2",
            parameters={"password": password},
        )
        ch_client.command(f"GRANT SELECT ON {database}.* TO {user}")
        target = ch_target()
        set_current_auth(None)  # auth off: the dev posture
        await handle_tracker_source_add(
            TrackerSourceAddInput(
                org=org,
                name=db.source,
                host=target["host"],
                port=int(target["port"]),
                secure=bool(target["secure"]),
                database=database,
                user=user,
                password=password,
                namespaces=[
                    TrackerSourceNamespaceSpec(namespace=namespace, repos=["acme/widgets"])
                ],
            )
        )
        yield db, org, namespace, user
    finally:
        ch = get_client()
        if not ch.connected:  # an app's shutdown in the test disconnected it
            await ch.connect()
        await registry_sources.deactivate_source(org, db.source)
        ch_client.command(f"DROP USER IF EXISTS {user}")
        ch_client.command(f"DROP DATABASE IF EXISTS {database}")


async def test_each_org_reads_its_own_database_through_its_own_credential(
    second_org: Any, ch_client: Any
) -> None:
    from server.tracker.domain import sources
    from server.tracker.store.source import TrackerSource

    db, org, namespace, user = second_org
    assert sources.key_for(org, db.source) == sources.registry_key(org, db.source)
    assert sources.key_for(db.org, db.source) == db.source
    theirs = await TrackerSource(org, namespace).items_by_number(org, namespace, [1, ONLY_IN_B])
    mine = await TrackerSource(db.org, db.public).items_by_number(db.org, db.public, [1, ONLY_IN_B])
    assert {r["number"] for r in theirs.values()} == {1, ONLY_IN_B}
    assert {r["number"] for r in mine.values()} == {1}
    # org B's reads ran under its own user and its own client name
    assert _client_queries(ch_client, f"loom-tracker-live-{org}.{db.source}") > 0
    users = ch_client.query(
        "SELECT DISTINCT user FROM system.query_log "
        "WHERE startsWith(http_user_agent, {agent:String}) AND type = 'QueryFinish'",
        parameters={"agent": f"loom-tracker-live-{org}.{db.source} "},
    ).result_rows
    assert users == [(user,)]


async def test_each_orgs_links_and_answer_read_its_own_record(second_org: Any) -> None:
    from server.tracker.api.models import TrackerAnswerInput, TrackerLinksInput
    from server.tracker.app import handlers

    db, org, namespace, _ = second_org

    async def record(o: str, ns: str) -> dict[str, Any]:
        out = await handlers.handle_tracker_links(
            TrackerLinksInput(org=o, namespace=ns, issue_number=ONLY_IN_B)
        )
        return out.record

    async def answer(o: str, ns: str) -> str:
        out = await handlers.handle_tracker_answer(
            TrackerAnswerInput(org=o, namespace=ns, anchors={"numbers": [ONLY_IN_B]})
        )
        return out.model_dump_json()

    assert await record(org, namespace) == {"status": "served", "numbers": [FIX_IN_B]}
    assert await record(db.org, db.public) == {"status": "empty", "numbers": []}
    assert TITLE_IN_B in await answer(org, namespace)
    assert TITLE_IN_B not in await answer(db.org, db.public)


async def test_one_orgs_search_leg_never_reads_the_other_orgs_database(
    second_org: Any, ch_client: Any
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.memory.app.loom_search.tracker_leg import prepare_tracker_search, tracker_leg
    from server.operations.base import Role

    db, org, _, _ = second_org
    theirs, mine = f"loom-tracker-live-{org}.{db.source}", f"loom-tracker-live-{db.source}"
    before = _client_queries(ch_client, theirs), _client_queries(ch_client, mine)
    set_current_auth(
        AuthInfo(
            subject="tracker-reader",
            org=db.org,
            namespaces=(db.public,),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        plan = await prepare_tracker_search("spindle jams", org=db.org)
        assert plan is not None and set(plan.namespaces) == {db.public}
        result = await tracker_leg("spindle jams", plan=plan)
    finally:
        set_current_auth(None)
    assert TITLE_IN_B not in json.dumps(result, default=str)
    after = _client_queries(ch_client, theirs), _client_queries(ch_client, mine)
    assert after[0] == before[0] and after[1] > before[1]


async def test_each_org_lists_only_its_own_source(second_org: Any) -> None:
    from server.tracker.api.models import TrackerSourceListInput
    from server.tracker.app.sources import handle_tracker_source_list

    db, org, namespace, _ = second_org
    theirs = await handle_tracker_source_list(TrackerSourceListInput(org=org))
    mine = await handle_tracker_source_list(TrackerSourceListInput(org=db.org))
    assert [(s["name"], s["origin"], s["database"]) for s in theirs.sources] == [
        (db.source, "registry", f"{db.database}_b")
    ]
    assert [n["namespace"] for n in theirs.sources[0]["namespaces"]] == [namespace]
    assert [(s["name"], s["origin"], s["database"]) for s in mine.sources] == [
        (db.source, "config", db.database)
    ]
    assert namespace not in str(mine.model_dump())


async def test_another_orgs_namespace_answers_as_one_nobody_configured(second_org: Any) -> None:
    from server.core.errors import LoomServerError
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app import handlers

    db, _, namespace, _ = second_org

    async def answer(ns: str) -> tuple[str, ...]:
        try:
            out = await handlers.handle_tracker_item(
                TrackerItemInput(org=db.org, namespace=ns, numbers=[ONLY_IN_B])
            )
        except LoomServerError as e:
            detail = e.to_detail()
            return ("refused", detail["code"], detail["message"].replace(ns, "NS"))
        return ("answered", out.model_dump_json().replace(ns, "NS"))

    assert await answer(namespace) == await answer(NOBODY)


async def test_a_token_reads_nothing_of_another_org_over_http_or_mcp(
    second_org: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Org B's token on org A's namespace, naming org A or no org, and org A's token naming
    org B on org B's namespace: each answer is the one a namespace nobody configured gets.
    Org B's token naming no org reads its own namespace, over HTTP and MCP."""
    import httpx

    from server.main import app
    from server.settings import settings

    db, org, namespace, _ = second_org
    monkeypatch.setattr(settings, "auth_required", True)
    reader_a = mint_test_token(org=db.org, namespaces=["*"], roles=["viewer"], subject="reader-a")
    reader_b = mint_test_token(org=org, namespaces=["*"], roles=["viewer"], subject="reader-b")
    reads = {
        "tracker.item": {"numbers": [ONLY_IN_B]},
        "tracker.links": {"issue_number": ONLY_IN_B},
        "tracker.answer": {"anchors": {"numbers": [ONLY_IN_B]}},
    }
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def shown(token: str, op: str, body: dict[str, Any], ns: str) -> Any:
                r = await client.post(
                    f"/v1/{op}",
                    json={**body, "namespace": ns},
                    headers={"Authorization": f"Bearer {token}"},
                )
                return r.status_code, _timeless(json.loads(r.text.replace(ns, "NS")))

            for op, body in reads.items():
                for named in ({"org": db.org}, {}):
                    on_theirs = await shown(reader_b, op, {**named, **body}, db.public)
                    assert on_theirs == await shown(reader_b, op, {**named, **body}, NOBODY), op
                    assert TITLE_IN_B not in json.dumps(on_theirs)
                across = {"org": org, **body}
                assert await shown(reader_a, op, across, namespace) == await shown(
                    reader_a, op, across, NOBODY
                ), op
            own = await client.post(
                "/v1/tracker.item",
                json={"namespace": namespace, "numbers": [ONLY_IN_B]},
                headers={"Authorization": f"Bearer {reader_b}"},
            )
            mcp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "loom_tracker_item",
                        "arguments": {"namespace": namespace, "numbers": [ONLY_IN_B]},
                    },
                },
                headers={"Authorization": f"Bearer {reader_b}"},
            )
    assert own.status_code == 200 and TITLE_IN_B in own.text, own.text[:300]
    assert mcp.status_code == 200 and TITLE_IN_B in mcp.text, mcp.text[:300]
