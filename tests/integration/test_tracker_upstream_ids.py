"""A mapped tracker's item ids on a live tracker database: they follow the upstream id the
mapping names, else `source_id`, and no visibility, while an edge names its ends by ref.
An item made public keeps the links written while it was private, an item made private
keeps its links where a namespace reads it, a far end resolves to its row, and an item
moved to another repository keeps its id where it has an upstream id; the links written
under its earlier ref resolve through `item_aliases` either way.

Two sources map one team database: `upstream` names the items' upstream ids and `plain`
does not, each read by a standard and a restricted namespace of `acme/widgets`. Issue 1
was private when PR 10's `fixes` link to it was written (`github_issue_private`) and is
public now; issue 4 was public when PR 12's `fixes` link to it was written and is private
now. Issue 2 moved from `acme/gadgets#4`, under which issue 3 names it in a `references`
link, and PR 11 names it by its current ref."""

from __future__ import annotations

import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import ch_target, unique_org

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

REPO, MOVED_FROM = "acme/widgets", "acme/gadgets#4"


@dataclass
class TeamDb:
    org: str
    database: str
    # source key -> its standard namespace
    namespaces: dict[str, str]
    # source key -> its restricted namespace
    restricted: dict[str, str]


def _mapping(database: str, *, upstream: bool) -> dict[str, Any]:
    ref = {"concat": ["repo", {"lit": "#"}, "n"]}
    node = {"upstream_id": "node"} if upstream else {}
    item = {"source_id": ref, "title": "title", "created_at": "opened", **node}
    return {
        "tables": {
            "github_issues": {
                "source": f"{database}.tickets",
                "final": True,
                "columns": {**item, "number": "n", "is_private": "private"},
            },
            "github_prs": {
                "source": f"{database}.changes",
                "columns": {**item, "number": "n", "pr_number": "n", "is_merged": {"lit": 1}},
            },
            "edges": {
                "source": f"{database}.links",
                "columns": {
                    "from_ref": "src",
                    "to_ref": "dst",
                    "from_type": "src_type",
                    "to_type": "dst_type",
                    "rel_type": "rel",
                    "created_at": "at",
                },
            },
            "item_aliases": {
                "source": f"{database}.moves",
                "columns": {
                    "source_id": "ref",
                    "earlier_source_id": "earlier",
                    "moved_at": "moved",
                },
            },
        }
    }


def _fill(ch_client: Any, database: str) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    for ddl in (
        "tickets (node String, repo String, n UInt32, title String, private UInt8, "
        "opened DateTime64(3), version UInt64) ENGINE = ReplacingMergeTree(version) "
        "ORDER BY (repo, n)",
        "changes (node String, repo String, n UInt32, title String, opened DateTime64(3)) "
        "ENGINE = MergeTree ORDER BY (repo, n)",
        "links (src String, dst String, src_type String, dst_type String, rel String, "
        "at DateTime64(3)) ENGINE = MergeTree ORDER BY (rel, src, dst)",
        "moves (ref String, earlier String, moved DateTime64(3)) ENGINE = MergeTree "
        "ORDER BY (ref, earlier)",
    ):
        ch_client.command(f"CREATE TABLE {database}.{ddl}")
    ch_client.insert(
        f"{database}.tickets",
        [
            # issue 1 was private, and is public in a later version of its row
            ["I_1", REPO, 1, "Widget crash", 1, now, 1],
            ["I_1", REPO, 1, "Widget crash", 0, now, 2],
            ["I_2", REPO, 2, "Moved widget issue", 0, now, 1],
            ["I_3", REPO, 3, "Widget report", 0, now, 1],
            # issue 4 was public, and is private in a later version of its row
            ["I_4", REPO, 4, "Widget leak", 0, now, 1],
            ["I_4", REPO, 4, "Widget leak", 1, now, 2],
        ],
        column_names=["node", "repo", "n", "title", "private", "opened", "version"],
    )
    ch_client.insert(
        f"{database}.changes",
        [
            ["P_10", REPO, 10, "Fix crash", now],
            ["P_11", REPO, 11, "Fix moved issue", now],
            ["P_12", REPO, 12, "Fix leak", now],
        ],
        column_names=["node", "repo", "n", "title", "opened"],
    )
    ch_client.insert(
        f"{database}.links",
        [
            [f"{REPO}#10", f"{REPO}#1", "github_pr", "github_issue_private", "fixes", now],
            [f"{REPO}#3", MOVED_FROM, "github_issue", "github_issue", "references", now],
            [f"{REPO}#11", f"{REPO}#2", "github_pr", "github_issue", "fixes", now],
            [f"{REPO}#12", f"{REPO}#4", "github_pr", "github_issue", "fixes", now],
        ],
        column_names=["src", "dst", "src_type", "dst_type", "rel", "at"],
    )
    ch_client.insert(
        f"{database}.moves",
        [[f"{REPO}#2", MOVED_FROM, now - timedelta(days=1)]],
        column_names=["ref", "earlier", "moved"],
    )


@pytest.fixture
async def team_db(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.boot import _register_tracker_namespaces_once
    from server.core.ch import get_client, set_query_tag
    from server.settings import settings
    from server.tracker.domain import sources as tracker_sources
    from server.tracker.store.source import contract_reports, qa_intel, reset_cache_for_tests

    ch = get_client()
    await ch.connect()
    set_query_tag("test.tracker_upstream_ids")
    suffix = uuid.uuid4().hex[:12]
    database = user = f"tracker_upstream_{suffix}"
    password = secrets.token_hex(24)
    db = TeamDb(
        org=unique_org("tracker-upstream"),
        database=database,
        namespaces={
            f"up{suffix}": f"tracker-{suffix}-upstream",
            f"pl{suffix}": f"tracker-{suffix}-plain",
        },
        restricted={
            f"up{suffix}": f"tracker-{suffix}-upstream-r",
            f"pl{suffix}": f"tracker-{suffix}-plain-r",
        },
    )
    ch_client.command(f"CREATE DATABASE {database}")
    try:
        _fill(ch_client, database)
        ch_client.command(
            f"CREATE USER {user} IDENTIFIED BY {{password:String}} SETTINGS readonly=2",
            parameters={"password": password},
        )
        ch_client.command(f"GRANT SELECT ON {database}.* TO {user}")
        ch_client.command(f"GRANT SELECT ON system.columns TO {user}")
        target = ch_target()
        endpoint = {
            "host": target["host"],
            "port": target["port"],
            "secure": target["secure"],
            "database": database,
        }
        sources = {
            key: {**endpoint, "mapping": _mapping(database, upstream=key.startswith("up"))}
            for key in db.namespaces
        }
        monkeypatch.setattr(settings, "tracker_live_serve", True)
        monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
        monkeypatch.setattr(
            settings,
            "tracker_sources_json",
            json.dumps(
                {
                    "sources": sources,
                    "namespaces": {
                        **{
                            ns: {"org": db.org, "source": key, "repos": [REPO]}
                            for key, ns in db.namespaces.items()
                        },
                        **{
                            ns: {
                                "org": db.org,
                                "source": key,
                                "repos": [REPO],
                                "restricted": True,
                                "audience": {"containers": [REPO]},
                            }
                            for key, ns in db.restricted.items()
                        },
                    },
                }
            ),
        )
        monkeypatch.setattr(
            settings,
            "tracker_credentials_json",
            json.dumps({key: {"user": user, "password": password} for key in db.namespaces}),
        )
        tracker_sources.reset_for_tests()
        reset_cache_for_tests()
        assert not await _register_tracker_namespaces_once(ch)
        yield db
    finally:
        reset_cache_for_tests()
        contract_reports.reset_for_tests()
        await qa_intel.close()
        await ch.disconnect()
        ch_client.command(f"DROP USER IF EXISTS {user}")
        ch_client.command(f"DROP DATABASE IF EXISTS {database}")


async def _edges(db: TeamDb, key: str, ref: str) -> list[tuple[str, str, str]]:
    from server.tracker.store.source import TrackerSource

    ns = db.namespaces[key]
    rows = await TrackerSource(db.org, ns).edges_from(db.org, ns, [ref])
    return [(e["rel_type"], e["direction"], e["dst_ref"]) for e in rows]


async def _item(db: TeamDb, ns: str, number: int) -> dict[str, Any]:
    """What `tracker.item` answers for `number` on `ns`."""
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app import handlers

    out = await handlers.handle_tracker_item(
        TrackerItemInput(org=db.org, namespace=ns, numbers=[number])
    )
    return out.model_dump(mode="json")


def _keys(db: TeamDb) -> list[str]:
    return sorted(db.namespaces, reverse=True)  # the upstream source first


async def test_an_item_made_public_keeps_the_link_written_while_it_was_private(team_db) -> None:
    for key in _keys(team_db):
        assert await _edges(team_db, key, f"{REPO}#1") == [("fixes", "in", f"{REPO}#10")], key
        # from the other end, the far end named by ref resolves to the issue's row
        assert await _edges(team_db, key, f"{REPO}#10") == [("fixes", "out", f"{REPO}#1")], key
        (item,) = (await _item(team_db, team_db.namespaces[key], 1))["items"]
        assert item["tracker"]["fixed_by"] == [10], key


async def test_an_item_made_private_keeps_its_links_where_a_namespace_reads_it(team_db) -> None:
    """A restricted namespace reads the private issue 4 with the link written while it was
    public; a standard one reads it as unknown, which is the privacy rule, not its id."""
    for key in _keys(team_db):
        (item,) = (await _item(team_db, team_db.restricted[key], 4))["items"]
        assert item["tracker"]["fixed_by"] == [12], key
        public = await _item(team_db, team_db.namespaces[key], 4)
        assert (public["items"], public["unknown"]) == ([], [4]), key


async def test_a_moved_item_keeps_the_links_of_its_earlier_and_current_refs(team_db) -> None:
    for key in _keys(team_db):
        assert await _edges(team_db, key, f"{REPO}#2") == [
            ("fixes", "in", f"{REPO}#11"),
            ("references", "in", f"{REPO}#3"),
        ], key
        # the link under the earlier ref resolves to the item's current ref
        assert await _edges(team_db, key, f"{REPO}#3") == [("references", "out", f"{REPO}#2")], key


async def test_the_id_follows_the_upstream_id_the_mapping_names_else_the_ref(
    team_db, ch_client
) -> None:
    """With the upstream id mapped, the moved issue's id is the one its upstream id gives,
    whichever repository holds it; unmapped, the one its current ref gives."""
    from server.tracker.domain.item_ids import item_id
    from server.tracker.store.source import TrackerSource, contract_reports

    expected = {"up": item_id("issue", "I_2"), "pl": item_id("issue", f"{REPO}#2")}
    for key, ns in team_db.namespaces.items():
        source = TrackerSource(team_db.org, ns)
        # the check runs as before a read, and caches the source's report
        assert not await source.lacking(("github_issues",))
        assert source.cfg is not None
        report = contract_reports.cached(source.cfg.credential)
        assert report is not None and report.ok, report
        sql = report.rewrite(
            f"SELECT toString(id) AS id FROM {team_db.database}.github_issues FINAL"
            f" WHERE source_id = '{REPO}#2'",
            team_db.database,
        )
        (row,) = ch_client.query(sql).named_results()
        assert row["id"] == str(expected[key[:2]]), key
