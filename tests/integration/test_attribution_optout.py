"""A namespace's attribution opt-out on the real schema: one namespace holding two Zoom
transcripts where Ana speaks or attends and one without her. The dry run of adding her
counts the two maps and writes nothing; the confirm with its `preview_sha256` stores the
list, files one audit row of counts, and the rewrite it starts stores each map again
with her turns read as `Participant`, her name and email out of its participants and
every word kept, no older version left, each map's purge row naming `older_versions`; a
meeting written later reads her the same way.
A confirm after the namespace changed is refused, and only an admin reads the list.

A collection takes the same change through `collection.settings_set`: its dry run counts
its two maps naming her, `loom call collection.settings_set ... dry_run:=true` answers the
same counts and hash, a body naming the hash `preview_hash` is a dry run that names the
key in `ignored_args`, and after the confirm both maps read her as `Participant`, her
email out of their speaker keys, while `collection.list` shows the entry to its admin and
null to a viewer. An admin of another namespace is answered for the collection exactly as
for one that does not exist. `loom namespace set` previews an ordinary namespace's change,
prints the line that applies it, and that line confirms it with the namespace's tags kept.

A defect these fail on: a column the registry refuses, a dry run that writes, a hash the
confirm does not match, a rewrite that drops a word or leaves her name in the text, the
participants, the speaker keys or an older version, an audit row that names her, a purge
row that reads as the whole map purged, a later write that stores her name, a list served
to a viewer, an answer that tells another namespace's admin the collection exists, and a
CLI confirm that drops a tag.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import shlex
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.knowledge.app import speaker_documents
from server.knowledge.app.removal_audit import PURGED, address_sha256
from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
LATER = "The rollout notes go out with the release on Tuesday."
_ROWS = (
    "SELECT title, content FROM loom.documents"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_AUDIT = (
    "SELECT event_type, subject FROM loom.audit_log"
    " WHERE org = {org:String} AND event_type IN"
    " ('namespace.attribution_opt_out.changed', 'knowledge.document.rewritten',"
    " 'knowledge.document.purged')"
)


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return dict(r.json())


def test_an_opt_out_previews_rewrites_the_stored_maps_and_every_later_write(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("attribution-optout"), f"eng-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada@acme.test")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    owner = {"org": org, "namespace": ns, "owner_email": "ada@acme.test"}
    _post(url, admin, "namespace.register", owner)
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> tuple[str, str, str]:
        await sources_store.insert_source(weekly)
        planning = await _speakers.meeting(
            weekly, "Weekly planning", [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN]
        )
        standup = await _speakers.meeting(weekly, "Standup", [("Ben Ortiz", DEMO)], [ANA, BEN])
        solo = await _speakers.meeting(weekly, "Ben's notes", [("Ben Ortiz", LATER)], [BEN])
        return planning, standup, solo

    planning, standup, solo = run(seed)
    change = {**owner, "attribution_opt_out_add": [f"Ana Ruiz <{EMAIL}>"]}

    dry = _post(url, admin, "namespace.register", {**change, "dry_run": True})
    preview = dry["attribution_preview"]
    assert (preview["meeting_maps"], preview["held"], preview["mirrored"]) == (2, 0, False)
    assert len(preview["preview_sha256"]) == 64 and not dry["registered"]
    got = _post(url, admin, "namespace.get", {"org": org, "namespace": ns})
    assert got["attribution_opt_out"] == [], "a dry run writes nothing"

    # A map written since the dry run changes what the confirm would rewrite.
    late = run(lambda: _speakers.meeting(weekly, "Retro", [("Ana Ruiz", LATER)], [ANA, BEN]))
    stale = _call(url, admin, "namespace.register", {**change, **_sha(preview)})
    assert stale.status_code == 409 and stale.json()["detail"]["reason"] == "preview_changed"

    preview = _post(url, admin, "namespace.register", {**change, "dry_run": True})[
        "attribution_preview"
    ]
    done = _post(url, admin, "namespace.register", {**change, **_sha(preview)})
    assert done["attribution_preview"]["meeting_maps"] == 3
    assert done["attribution_preview"]["preview_sha256"] == ""

    def rewritten() -> bool:
        heads = run(lambda: speaker_documents.load_current(org, ns, [planning, standup, late]))
        return all("Ana Ruiz" not in d.text for d in heads.values()) and all(
            ANA not in d.turn_map.participants for d in heads.values()
        )

    def purged() -> bool:
        """No version of the rewritten maps, the head or one below it, names her."""
        return not any(
            "Ana Ruiz" in content or EMAIL in content
            for uri in (planning, standup, late)
            for _title, content in ch_client.query(
                _ROWS, parameters={"org": org, "ns": ns, "uri": uri}
            ).result_rows
        )

    wait_until(rewritten, max_wait=60, interval=1, description="the opt-out's rewrite")
    wait_until(purged, max_wait=30, interval=1, description="the older versions' purge")
    [(_title, text)] = ch_client.query(
        _ROWS, parameters={"org": org, "ns": ns, "uri": planning}
    ).result_rows
    assert f"Participant: {SHIP}\n\nBen Ortiz: {DEMO}" in text, "every word kept"
    assert (
        len(ch_client.query(_ROWS, parameters={"org": org, "ns": ns, "uri": solo}).result_rows) == 1
    )

    # A meeting written after the confirm reads her as Participant too.
    later = run(
        lambda: _speakers.meeting(
            weekly, "Planning again", [("Ana Ruiz", LATER), ("Ben Ortiz", DEMO)], [ANA, BEN]
        )
    )
    [(_title, text)] = ch_client.query(
        _ROWS, parameters={"org": org, "ns": ns, "uri": later}
    ).result_rows
    assert f"Participant: {LATER}\n\nBen Ortiz: {DEMO}" in text and "Ana" not in text

    # A second dry run finds nothing left to rewrite.
    again = _post(url, admin, "namespace.register", {**change, "dry_run": True})
    assert again["attribution_preview"]["meeting_maps"] == 0

    maps = {address_sha256(u) for u in (planning, standup, late)}

    def audited() -> list[tuple[str, str]]:
        return list(ch_client.query(_AUDIT, parameters={"org": org}).result_rows)

    def purge_rows_written() -> bool:
        return {json.loads(s)["address_sha256"] for e, s in audited() if e == PURGED} == maps

    wait_until(purge_rows_written, max_wait=30, interval=1, description="the purge's audit rows")
    rows = audited()
    for subject in (json.loads(s) for e, s in rows if e == PURGED):
        pass_id = subject.pop("pass_id")
        address = subject.pop("address_sha256")
        assert pass_id
        assert address in maps
        assert subject == {
            "purge_cause": "attribution_opt_out",
            "older_versions": True,
            "mechanism": "attribution_opt_out",
        }
    changed = [json.loads(s) for e, s in rows if e == "namespace.attribution_opt_out.changed"]
    assert changed == [{"added": 1, "removed": 0, "meeting_maps": 3, "held": 0}]
    assert EMAIL not in json.dumps(rows) and "Ana Ruiz" not in json.dumps(rows)
    causes = [json.loads(s).get("cause") for e, s in rows if e == "knowledge.document.rewritten"]
    assert causes and set(causes) == {"attribution_opt_out"}

    shown = _post(url, admin, "namespace.get", {"org": org, "namespace": ns})
    [entry] = shown["attribution_opt_out"]
    assert entry["hint"] == "a•••@acme.test"
    seen = _post(url, viewer, "namespace.get", {"org": org, "namespace": ns})
    assert seen["attribution_opt_out"] is None


def _sha(preview: dict[str, Any]) -> dict[str, str]:
    return {"preview_sha256": preview["preview_sha256"]}


def _loom(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """`loom` run in this process, as a person types it; its exit code and output."""
    from loom import cli

    capsys.readouterr()
    code = cli.main(list(argv))
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_a_collections_opt_out_is_previewed_alike_over_http_and_the_cli_then_rewrites_its_maps(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    org, col = unique_org("attribution-optout-col"), f"col-s-{uuid.uuid4().hex[:6]}"
    url = control_plane_url
    admin = mint_test_token(
        org=org,
        namespaces=[col],
        roles=["admin"],
        subject="ada@example.com",
        is_service_account=False,
    )
    viewer = mint_test_token(
        org=org,
        namespaces=[col],
        roles=["viewer"],
        subject="vic@example.com",
        is_service_account=False,
    )
    _post(url, admin, "collection.create", {"org": org, "namespace": col})
    grant = {"org": org, "namespace": col, "subject": "vic@example.com", "role": "viewer"}
    _post(url, admin, "grants.create", grant)
    weekly = _speakers.source(org, col, "Weekly planning", "recording")

    async def seed() -> tuple[str, str]:
        await sources_store.insert_source(weekly)
        planning = await _speakers.meeting(
            weekly, "Weekly planning", [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN]
        )
        standup = await _speakers.meeting(weekly, "Standup", [("Ben Ortiz", DEMO)], [ANA, BEN])
        return planning, standup

    planning, standup = run(seed)
    person = f"Ana Ruiz <{EMAIL}>"
    change = {"org": org, "namespace": col, "attribution_opt_out_add": [person]}

    dry = _post(url, admin, "collection.settings_set", {**change, "dry_run": True})
    preview = dry["attribution_preview"]
    assert (preview["meeting_maps"], preview["held"], dry["changed"]) == (2, 0, False)
    # The same dry run through `loom call`, as the MCP refusal tells a person to run it.
    monkeypatch.setenv("LOOM_API_KEY", admin)
    code, out, err = _loom(
        capsys,
        "call",
        "collection.settings_set",
        f"org={org}",
        f"namespace={col}",
        f"attribution_opt_out_add:={json.dumps([person])}",
        "dry_run:=true",
        "--org",
        org,
        "--server",
        url,
    )
    assert code == 0, err
    assert json.loads(out)["attribution_preview"] == preview

    # A body that names the hash under another key is a dry run: it writes nothing.
    renamed = _post(
        url, admin, "collection.settings_set", {**change, "preview_hash": preview["preview_sha256"]}
    )
    assert "preview_hash" in renamed["ignored_args"] and not renamed["changed"]
    assert renamed["attribution_preview"]["preview_sha256"] == preview["preview_sha256"]

    done = _post(url, admin, "collection.settings_set", {**change, **_sha(preview)})
    assert done["changed"] and done["attribution_preview"]["meeting_maps"] == 2

    def rewritten() -> bool:
        heads = run(lambda: speaker_documents.load_current(org, col, [planning, standup]))
        return len(heads) == 2 and all(
            "Ana Ruiz" not in d.text and ANA not in d.turn_map.participants for d in heads.values()
        )

    wait_until(rewritten, max_wait=30, interval=1, description="the opt-out's rewrite")
    heads = run(lambda: speaker_documents.load_current(org, col, [planning]))
    assert f"Participant: {SHIP}\n\nBen Ortiz: {DEMO}" in heads[planning].text, "every word kept"
    keys = run(lambda: _speaker_keys(org, col, planning))
    assert f"email:{EMAIL}" not in keys and keys, keys

    listed = _post(url, admin, "collection.list", {"org": org})
    [entry] = [c for c in listed["collections"] if c["namespace"] == col]
    assert [e["hint"] for e in entry["attribution_opt_out"]] == ["a•••@acme.test"]
    seen = _post(url, viewer, "collection.list", {"org": org})
    [entry] = [c for c in seen["collections"] if c["namespace"] == col]
    assert entry["attribution_opt_out"] is None


def test_an_admin_of_another_namespace_finds_no_collection_to_change(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, col = unique_org("attribution-optout-iso"), f"col-s-{uuid.uuid4().hex[:6]}"
    url = control_plane_url
    owner = mint_test_token(
        org=org,
        namespaces=[col],
        roles=["admin"],
        subject="ada@example.com",
        is_service_account=False,
    )
    _post(url, owner, "collection.create", {"org": org, "namespace": col})
    other = mint_test_token(
        org=org,
        namespaces=["eng"],
        roles=["admin"],
        subject="eve@example.com",
        is_service_account=False,
    )
    change = {"attribution_opt_out_add": [EMAIL], "dry_run": True}

    theirs = _call(url, other, "collection.settings_set", {"org": org, "namespace": col, **change})
    missing = f"col-gone-{uuid.uuid4().hex[:6]}"
    none = _call(
        url, other, "collection.settings_set", {"org": org, "namespace": missing, **change}
    )

    assert (theirs.status_code, _without_ids(theirs.json())) == (
        none.status_code,
        _without_ids(none.json(), missing, col),
    )


def _without_ids(body: Any, name: str = "", replacement: str = "") -> Any:
    """`body` without what differs between two calls: the request id, and `name`."""
    text = json.dumps(body).replace(name, replacement) if name else json.dumps(body)
    found = json.loads(text)
    if isinstance(found.get("detail"), dict):
        found["detail"].pop("request_id", None)
    found.pop("request_id", None)
    return found


def test_loom_namespace_set_previews_then_confirms_and_keeps_the_tags(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    org, ns = unique_org("attribution-optout-cli"), f"eng-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada@acme.test")
    tags = ["team-a", "traffic_class:interactive"]
    _post(
        url,
        admin,
        "namespace.register",
        {"org": org, "namespace": ns, "owner_email": "ada@acme.test", "tags": tags},
    )
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> str:
        await sources_store.insert_source(weekly)
        return await _speakers.meeting(
            weekly, "Weekly planning", [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN]
        )

    planning = run(seed)
    monkeypatch.setenv("LOOM_API_KEY", admin)
    scope = ("--org", org, "--server", url)
    add = f"attribution_opt_out_add:={json.dumps([f'Ana <{EMAIL}>'])}"

    code, out, err = _loom(capsys, "namespace", "set", ns, add, *scope)

    assert code == 0, err
    assert f"dry run of namespace.register for {ns}:" in out
    assert "1 stored meeting map names these people; nothing was written." in out
    [apply] = [
        line.removeprefix("apply: ") for line in out.splitlines() if line.startswith("apply: ")
    ]
    got = _post(url, admin, "namespace.get", {"org": org, "namespace": ns})
    assert got["attribution_opt_out"] == [], "a dry run writes nothing"

    argv = shlex.split(apply)
    assert argv[:4] == ["loom", "namespace", "set", ns] and "--apply" in argv
    code, out, err = _loom(capsys, *argv[1:], "--server", url)

    assert code == 0, err
    got = _post(url, admin, "namespace.get", {"org": org, "namespace": ns})
    assert [e["hint"] for e in got["attribution_opt_out"]] == ["a•••@acme.test"]
    assert sorted(got["tags"]) == sorted(tags), "the confirm keeps the tags"

    def rewritten() -> bool:
        heads = run(lambda: speaker_documents.load_current(org, ns, [planning]))
        return planning in heads and f"Participant: {SHIP}" in heads[planning].text

    wait_until(rewritten, max_wait=30, interval=1, description="the opt-out's rewrite")


async def _speaker_keys(org: str, ns: str, uri: str) -> list[str]:
    """The speaker keys of the address's newest map."""
    from server.core.repo_base import _default_client

    rows = await _default_client().query_all(
        "SELECT speaker_keys FROM loom.discussion_turns FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String}"
        " ORDER BY revision DESC LIMIT 1",
        params={"org": org, "ns": ns, "uri": uri},
    )
    return [str(k) for k in rows[0]["speaker_keys"]] if rows else []
