"""A shared source's `mine_decisions` switch against a running server and its
ClickHouse: `knowledge.source.update` writes it into the registry row, list and inspect
read it back, and every other column of the row is carried forward."""

from __future__ import annotations

import json
from typing import Any

from tests.integration._resources import unique_org
from tests.integration._sources import CONFIG, NAME, seed_source
from tests.integration.test_knowledge_sources import _post, _query

_CARRIED = (
    "source_id, kind, source_kind, config_json, items_json, credential_enc, secret_enc, "
    "access, credential_mode, created_by, active, pending_delete"
)


def _row(ch: Any, org: str, ns: str) -> dict[str, Any]:
    """The source's row with its `version`. `FINAL` answers the newest version whether
    or not the table's parts have merged: a merge of this `ReplacingMergeTree` keeps one
    row a name, so how many rows a read without `FINAL` finds depends on when it ran."""
    [row] = _query(
        ch,
        f"SELECT options_json, {_CARRIED}, version FROM loom.knowledge_sources FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}",
        org=org,
        ns=ns,
        name=NAME,
    )
    return row


def _shown(url: str, named: dict[str, str]) -> tuple[bool, bool]:
    """`mine_decisions` as list and as inspect answer it."""
    listed = _post(url, "knowledge.source.list", {k: named[k] for k in ("org", "namespace")})
    assert listed.status_code == 200, listed.text
    [entry] = [e for e in listed.json()["sources"] if e["name"] == NAME]
    inspected = _post(url, "knowledge.source.inspect", named)
    assert inspected.status_code == 200, inspected.text
    return entry["mine_decisions"], inspected.json()["mine_decisions"]


def test_the_switch_is_written_to_the_row_and_read_back(
    control_plane_url: str, ch_client: Any
) -> None:
    """A row seeded without the key mines. Off writes one new version whose options
    hold the key and whose other columns are the row's own; a restated value writes
    nothing; on writes the options a row without the key has."""
    org, ns = unique_org("kmine"), "team-kmine"
    seed_source(ch_client, org, ns)
    named = {"org": org, "namespace": ns, "name": NAME}
    seeded = _row(ch_client, org, ns)
    assert seeded["options_json"] == "{}" and _shown(control_plane_url, named) == (True, True)

    off = _post(control_plane_url, "knowledge.source.update", {**named, "mine_decisions": False})
    assert off.status_code == 200, off.text
    answer = off.json()
    assert (answer["name"], answer["config"], answer["added"], answer["removed"]) == (
        NAME,
        CONFIG,
        [],
        [],
    )
    assert _shown(control_plane_url, named) == (False, False)
    stored = _row(ch_client, org, ns)
    assert stored["version"] > seeded["version"]
    assert json.loads(stored["options_json"]) == {"mine_decisions": False}
    # The seeded row is in the form that names its items in its config alone; a rewrite
    # names its kind and items in their own columns too, and carries the rest.
    rewritten = ("options_json", "items_json", "source_kind", "version")
    assert {k: v for k, v in stored.items() if k not in rewritten} == {
        k: v for k, v in seeded.items() if k not in rewritten
    }
    assert (stored["source_kind"], json.loads(stored["config_json"])) == ("gdrive", CONFIG)

    again = _post(control_plane_url, "knowledge.source.update", {**named, "mine_decisions": False})
    assert again.status_code == 200, again.text
    assert _row(ch_client, org, ns)["version"] == stored["version"]

    on = _post(control_plane_url, "knowledge.source.update", {**named, "mine_decisions": True})
    assert on.status_code == 200, on.text
    assert _shown(control_plane_url, named) == (True, True)
    # Only the options and the version differ from the row that was off.
    last = _row(ch_client, org, ns)
    assert last["version"] > stored["version"]
    assert last == {**stored, "options_json": "{}", "version": last["version"]}

    # An update that names nothing to change is refused as before.
    nothing = _post(control_plane_url, "knowledge.source.update", named)
    assert nothing.status_code == 422 and nothing.json()["detail"]["code"] == "BAD_CONFIG"
