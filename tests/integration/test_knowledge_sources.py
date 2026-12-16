"""knowledge.source.* against a running server and its ClickHouse. A registry row
is seeded directly (an add needs a reachable source to probe), then read, asked
to sync and retired through the ops; the state and registry rows are read back.
The cases on the `repository` fixture need the deployment's code namespace
(LOOM_CODE_ORG / LOOM_CODE_NAMESPACE) and skip without it: the registry reads and
writes and the name rule, with documents written as the sync worker and as a caller."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests import end_user_issuer
from tests.integration._eventually import acl_change_adopted
from tests.integration._resources import unique_org
from tests.integration._sources import CONFIG, NAME, seed_source
from tests.integration._spawn import loom_server

_SOURCE_CREDENTIAL = "source-registry-secret-canary"


def _assert_no_source_secret(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            assert "credential" not in key.lower() or key == "credential_mode"
            assert key.lower() not in {
                "access_token",
                "refresh_token",
                "client_secret",
                "authorization",
            }
            _assert_no_source_secret(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_source_secret(item)
    elif isinstance(value, str):
        assert _SOURCE_CREDENTIAL not in value


def _post(url: str, op: str, body: dict[str, Any]) -> httpx.Response:
    # The writes share the namespace's per-op rate limit with the other tests of
    # the shared code namespace: wait out a 429 as it asks.
    for _ in range(10):
        resp = httpx.post(f"{url}/v1/{op}", json=body, timeout=30.0)
        if resp.status_code != 429:
            return resp
        time.sleep(float(resp.json()["detail"].get("retry_after_s") or 1))
    return resp


def _query(ch: Any, sql: str, **params: Any) -> list[dict[str, Any]]:
    result = ch.query(sql, parameters=params)
    return [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]


@pytest.fixture
def tenant(ch_client: Any, repository: Any) -> tuple[str, str, str]:
    """A source seeded on the deployment's code namespace: (org, namespace, name)."""
    name = repository.name()
    seed_source(ch_client, repository.org, repository.ns, name, credential=_SOURCE_CREDENTIAL)
    return repository.org, repository.ns, name


@pytest.fixture
def plain_source(ch_client: Any) -> tuple[str, str]:
    """A source on a namespace that is no repository's trunk."""
    org, ns = unique_org("ksrc"), "team-ksrc"
    seed_source(ch_client, org, ns)
    return org, ns


def test_list_and_inspect_read_the_registry(control_plane_url: str, tenant: Any) -> None:
    org, ns, name = tenant
    listed = _post(control_plane_url, "knowledge.source.list", {"org": org, "namespace": ns})
    assert listed.status_code == 200, listed.text
    body = listed.json()
    [entry] = [e for e in body["sources"] if e["name"] == name]
    assert (entry["name"], entry["kind"], entry["config"], entry["created_by"]) == (
        name,
        "gdrive",
        CONFIG,
        "alice",
    )
    assert (entry["credential_mode"], entry["access"], entry["owner_subject"]) == (
        "shared",
        "namespace",
        "",
    )
    _assert_no_source_secret(body)
    assert _SOURCE_CREDENTIAL not in listed.text
    seen = _post(
        control_plane_url, "knowledge.source.inspect", {"org": org, "namespace": ns, "name": name}
    )
    assert seen.status_code == 200, seen.text
    inspected = seen.json()
    assert inspected["documents"] == [] and inspected["config"] == CONFIG
    assert (inspected["credential_mode"], inspected["access"], inspected["owner_subject"]) == (
        "shared",
        "namespace",
        "",
    )
    _assert_no_source_secret(inspected)
    assert _SOURCE_CREDENTIAL not in seen.text
    missing = _post(
        control_plane_url, "knowledge.source.inspect", {"org": org, "namespace": ns, "name": "nope"}
    )
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "SOURCE_NOT_FOUND"


def test_a_listed_source_states_who_reads_its_copies(
    control_plane_url: str, plain_source: Any
) -> None:
    org, ns = plain_source
    listed = _post(control_plane_url, "knowledge.source.list", {"org": org, "namespace": ns})
    assert listed.status_code == 200, listed.text
    [entry] = listed.json()["sources"]
    seen = _post(
        control_plane_url, "knowledge.source.inspect", {"org": org, "namespace": ns, "name": NAME}
    )
    assert seen.status_code == 200, seen.text
    # A shared-credential source of folders: every reader of the namespace reads every
    # copy, and a later pass brings in what the folders then hold.
    assert entry["access_rule"] == {
        "reader_policy": "collection_wide",
        "reason": "",
        "stores_copy": True,
        "later_matches": True,
        "limits": [],
    }
    assert seen.json()["access_rule"] == entry["access_rule"]


def test_a_shared_source_answers_no_evidence_state(
    control_plane_url: str, plain_source: Any
) -> None:
    org, ns = plain_source
    seen = _post(
        control_plane_url, "knowledge.source.inspect", {"org": org, "namespace": ns, "name": NAME}
    )
    assert seen.status_code == 200, seen.text
    answer = seen.json()
    assert answer["credential_mode"] == "shared"
    # The field is on the wire, and a shared-credential source has no owner to answer a
    # listing state to.
    assert answer["permission_evidence"] == ""


def _as_user(url: str, org: str, user: str, op: str, body: dict[str, Any]) -> httpx.Response:
    headers = {"Authorization": f"Bearer {end_user_issuer.mint(org, user)}"}
    return httpx.post(f"{url}/v1/{op}", json={"org": org, **body}, headers=headers, timeout=30.0)


def test_a_non_member_gets_the_refusal_a_missing_collection_gives(
    control_plane_url: str, ch_client: Any
) -> None:
    if not end_user_issuer.configured():
        pytest.skip("no test end-user issuer: run `python -m tests.end_user_issuer <dir>`")
    org, tag = unique_org("ksrc"), uuid.uuid4().hex[:6]
    private, missing = f"col-private-{tag}", f"col-missing-{tag}"
    created = _as_user(
        control_plane_url, org, "alice", "collection.create", {"namespace": private, "parent": ""}
    )
    assert created.status_code == 200, created.text
    acl_change_adopted()
    seed_source(ch_client, org, private)
    own = _as_user(control_plane_url, org, "alice", "knowledge.source.list", {"namespace": private})
    assert own.status_code == 200 and [s["name"] for s in own.json()["sources"]] == [NAME]
    for op, named in (("knowledge.source.list", {}), ("knowledge.source.inspect", {"name": NAME})):
        closed = _as_user(control_plane_url, org, "bob", op, {"namespace": private, **named})
        absent = _as_user(control_plane_url, org, "bob", op, {"namespace": missing, **named})
        # One answer for a place the caller cannot read and one that does not exist: no
        # rule, no source, and nothing that tells the two apart.
        assert closed.status_code == absent.status_code != 200, (op, closed.text, absent.text)
        assert closed.json()["detail"]["code"] == absent.json()["detail"]["code"], op
        assert "access_rule" not in closed.text and "sources" not in closed.json()


def test_sync_now_and_remove_write_state_and_registry_rows(
    control_plane_url: str, tenant: Any, ch_client: Any
) -> None:
    org, ns, name = tenant
    asked = _post(
        control_plane_url,
        "knowledge.source.sync_now",
        {"org": org, "namespace": ns, "name": name, "full": True},
    )
    assert asked.status_code == 200, asked.text
    # The server under test runs no workers: the request waits. The source was never
    # synced, so its turn may start at once.
    answer = asked.json()
    starts = datetime.fromisoformat(answer.pop("starts_after"))
    assert abs(starts - datetime.now(UTC)) < timedelta(minutes=2)
    assert answer == {"name": name, "enabled": False, "copies": ""}
    [state] = _query(
        ch_client,
        "SELECT state_value, detail FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
        org=org,
        ns=ns,
        key=f"knowledge_source:{name}",
    )
    detail = json.loads(state["detail"])
    assert state["state_value"] == "" and detail["full"] is True
    # To the microsecond, the fraction always written: no two requests share a stamp.
    stamp = detail["requested_at"]
    assert datetime.fromisoformat(stamp).isoformat(timespec="microseconds") == stamp
    listed = _post(control_plane_url, "knowledge.source.list", {"org": org, "namespace": ns})
    assert listed.json()["enabled"] is False
    [entry] = [e for e in listed.json()["sources"] if e["name"] == name]
    # No pass has run: every field but the request is its empty value.
    assert entry["sync"] == {
        "requested_at": detail["requested_at"],
        "last_synced_at": "",
        "status": "",
        "reason": "",
        "verified_at": "",
        "copies_expired_at": "",
        "last_full_at": "",
        "absent_held": 0,
        "copies": 0,
        "silent": False,
        "copies_withheld_at": "",
        "copies_delete_at": "",
        "copies_withheld": None,
        "verified_gap_seconds": 0,
        "outside_bound": "",
        "next_due_at": "",
        "documents_seen": 0,
        "changed": 0,
        "removed": 0,
        "unconverted": 0,
        "unconverted_reasons": {},
        "skipped": 0,
        "error": "",
        "checks_held": [],
        "checks_held_total": 0,
        "cut_reason": "",
        "pending_extract": 0,
        "last_extracted_at": "",
        "extracted": 0,
        "flagged_pinned": 0,
        "unextracted": 0,
        "extract_error": "",
    }

    wrong = {"org": org, "namespace": ns, "name": name, "confirm": "x"}
    refused = _post(control_plane_url, "knowledge.source.remove", wrong)
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == "CONFIRM_REQUIRED"
    body = {"org": org, "namespace": ns, "name": name, "confirm": name, "delete_documents": True}
    removed = _post(control_plane_url, "knowledge.source.remove", body)
    assert removed.status_code == 200, removed.text
    assert removed.json() == {
        "name": name,
        "documents_pending": 0,
        "documents_on_hold": 0,
        "copies": "",
    }
    rows = _query(
        ch_client,
        "SELECT kind, config_json, credential_enc, created_by, active FROM loom.knowledge_sources FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}",
        org=org,
        ns=ns,
        name=name,
    )
    assert rows == [
        {
            "kind": "gdrive",
            "config_json": json.dumps(CONFIG, sort_keys=True),
            "credential_enc": "",
            "created_by": "alice",
            "active": False,
        }
    ]
    after = _post(control_plane_url, "knowledge.source.list", {"org": org, "namespace": ns})
    assert name not in [e["name"] for e in after.json()["sources"]]


def test_check_with_no_usable_credential_fails_closed(control_plane_url: str, tenant: Any) -> None:
    org, ns, name = tenant
    out = _post(
        control_plane_url, "knowledge.source.check", {"org": org, "namespace": ns, "name": name}
    )
    assert out.status_code == 200, out.text
    assert out.json()["reachable"] is False
    assert out.json()["summary"].startswith("credential_invalid")


def test_a_source_on_a_plain_namespace_serves_check_and_sync_now(
    control_plane_url: str, plain_source: Any
) -> None:
    org, ns = plain_source
    named = {"org": org, "namespace": ns, "name": NAME}
    for op in ("knowledge.source.check", "knowledge.source.sync_now"):
        out = _post(control_plane_url, op, named)
        assert out.status_code == 200, (op, out.text)
    assert _post(control_plane_url, "knowledge.source.inspect", named).status_code == 200
    removed = _post(control_plane_url, "knowledge.source.remove", {**named, "confirm": NAME})
    assert removed.status_code == 200, removed.text


@pytest.fixture(scope="module")
def self_service_off_url() -> Iterator[str]:
    """A server of its own with self-service document sources off. The setting comes from its
    environment, so no deployment-wide override reaches the shared server's other tests. Auth
    is off by name: the child inherits pytest's environment, and these requests carry no token."""
    env = {"LOOM_KNOWLEDGE_SOURCE_SELF_SERVICE_ENABLED": "false", "LOOM_AUTH_REQUIRED": "false"}
    with loom_server("ksrc-self-service-off", env) as url:
        yield url


def test_the_list_says_self_service_is_on_by_default(
    control_plane_url: str, plain_source: Any
) -> None:
    org, ns = plain_source
    listed = _post(control_plane_url, "knowledge.source.list", {"org": org, "namespace": ns})
    assert listed.status_code == 200, listed.text
    assert listed.json()["self_service"] is True


def test_self_service_off_refuses_add_and_rotate_and_keeps_the_reads(
    self_service_off_url: str, plain_source: Any
) -> None:
    org, ns = plain_source
    named = {"org": org, "namespace": ns, "name": NAME}
    add = {**named, "name": "other", "kind": "gdrive", "config": CONFIG, "credential": "{}"}
    for op, body in (
        ("knowledge.source.add", add),
        ("knowledge.source.rotate", {**named, "credential": "{}"}),
    ):
        out = _post(self_service_off_url, op, body)
        assert out.status_code == 422, (op, out.text)
        assert out.json()["detail"]["code"] == "SELF_SERVICE_OFF", (op, out.text)
    listed = _post(self_service_off_url, "knowledge.source.list", {"org": org, "namespace": ns})
    assert listed.status_code == 200, listed.text
    assert listed.json()["self_service"] is False
    assert [s["name"] for s in listed.json()["sources"]] == [NAME]
    assert _post(self_service_off_url, "knowledge.source.inspect", named).status_code == 200


def test_add_takes_a_namespace_that_is_not_a_repository(control_plane_url: str) -> None:
    body = {
        "org": unique_org("ksrc"),
        "namespace": "notes",
        "name": NAME,
        "kind": "gdrive",
        "config": CONFIG,
        "credential": "{}",
    }
    out = _post(control_plane_url, "knowledge.source.add", body)
    assert out.status_code == 422, out.text
    # Past the namespace: the probe refused the credential.
    assert out.json()["detail"]["code"] == "CREDENTIAL_REFUSED"
    out = _post(control_plane_url, "knowledge.source.add", {**body, "kind": "other"})
    assert out.json()["detail"]["code"] == "BAD_KIND"


def test_add_reads_a_recording_config_before_its_probe(control_plane_url: str) -> None:
    body = {
        "org": unique_org("ksrc"),
        "namespace": "notes",
        "name": NAME,
        "kind": "recording",
        "config": {"provider": "zoom", "ids": ["not-digits"]},
        "credential": "{}",
    }
    out = _post(control_plane_url, "knowledge.source.add", body)
    assert out.status_code == 422, out.text
    assert out.json()["detail"]["code"] == "BAD_CONFIG"
    body["config"] = {"provider": "zoom", "ids": [85746065432]}
    out = _post(control_plane_url, "knowledge.source.add", body)
    assert out.json()["detail"]["code"] == "CREDENTIAL_REFUSED"


# A token of the bot-token form: every Slack case below is refused before Slack is asked.
_SLACK_TOKEN = "xoxb-1234567890-0987654321-abcdefghij"


def _slack_add(org: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": "notes",
        "name": "eng-slack",
        "kind": "slack",
        "links": ["https://acme.slack.com/archives/C0123ABCD"],
        "credential": _SLACK_TOKEN,
        **kw,
    }


def _slack_token(org: str, roles: list[str]) -> dict[str, str]:
    from server.auth.jwt import mint_token

    token = mint_token(
        subject=f"sa:kslack-{uuid.uuid4().hex[:6]}",
        org=org,
        namespaces=["notes"],
        roles=roles,
        ttl_seconds=600,
        is_service_account=True,
    )
    return {"Authorization": f"Bearer {token}"}


def test_a_slack_add_without_the_attestation_answers_the_notice(control_plane_url: str) -> None:
    org = unique_org("kslack")
    out = _post(control_plane_url, "knowledge.source.add", _slack_add(org))
    assert out.status_code == 422, out.text
    detail = out.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "members_not_notified")
    assert detail["notice"].startswith("Loom now reads the public messages of this channel")
    configured = _slack_add(org, members_notified=True, config={"backfill_days": 30})
    del configured["links"]
    out = _post(control_plane_url, "knowledge.source.add", configured)
    assert out.status_code == 422, out.text
    assert out.json()["detail"]["code"] == "BAD_CONFIG"
    assert "not config" in out.json()["detail"]["message"]


def test_a_slack_add_needs_the_namespace_admin(control_plane_url: str) -> None:
    org = unique_org("kslack")
    out = httpx.post(
        f"{control_plane_url}/v1/knowledge.source.add",
        json=_slack_add(org, members_notified=True),
        headers=_slack_token(org, ["writer"]),
        timeout=30.0,
    )
    assert out.status_code == 403, out.text
    assert out.json()["detail"]["code"] == "AUTH_INSUFFICIENT"


def test_the_attestation_is_refused_on_mcp(control_plane_url: str) -> None:
    org = unique_org("kslack")
    rpc = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "loom_op",
            "arguments": {
                "op": "knowledge.source.add",
                "arguments": _slack_add(org, members_notified=True),
            },
        },
    }
    headers = {**_slack_token(org, ["admin", "writer"]), "Accept": "application/json"}
    out = httpx.post(f"{control_plane_url}/mcp", json=rpc, headers=headers, timeout=30.0)
    assert out.status_code == 200, out.text
    result = out.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "OP_NOT_ON_MCP"
    assert result["structuredContent"]["fields"] == ["members_notified"]


def test_read_again_is_an_option_of_a_slack_source(control_plane_url: str, tenant: Any) -> None:
    """Read again on a gdrive source is refused before any per-kind path, and its stored
    items are unchanged."""
    org, ns, name = tenant
    body = {"org": org, "namespace": ns, "name": name, "read_again": ["C0123ABCD"]}
    out = _post(control_plane_url, "knowledge.source.update", body)
    assert out.status_code == 422, out.text
    detail = out.json()["detail"]
    assert detail["code"] == "BAD_CONFIG"
    assert detail["message"] == "members_notified and read_again: options of a slack source"
    seen = _post(
        control_plane_url, "knowledge.source.inspect", {"org": org, "namespace": ns, "name": name}
    )
    assert seen.status_code == 200 and seen.json()["config"] == CONFIG


def _document(ch: Any, repo: Any, name: str, actor: str) -> str:
    """One live document tagged `source:<name>`, written as `actor`."""
    org, ns = repo.org, repo.ns
    uri = f"https://docs.example.com/{uuid.uuid4().hex}"
    repo.uris.append(uri)
    ch.insert(
        "loom.documents",
        [[org, ns, uri, "Deck", "text", [f"source:{name}"], time.time_ns(), actor]],
        column_names=[
            "org",
            "namespace",
            "source_uri",
            "title",
            "content",
            "tags",
            "version",
            "actor",
        ],
    )
    return uri


class _Repository:
    """The deployment's code namespace, and what a test wrote there: the finalizer
    deletes the documents and the registry rows, so no source row (a pending
    delete above all) outlives the test in a real repository namespace."""

    def __init__(self, org: str, ns: str) -> None:
        self.org, self.ns = org, ns
        self.names: list[str] = []
        self.uris: list[str] = []
        # Decision rows a test's sync mined.
        self.keys: list[str] = []

    def name(self) -> str:
        self.names.append(f"ksrc-{uuid.uuid4().hex[:8]}")
        return self.names[-1]


@pytest.fixture
def repository(control_plane_url: str, ch_client: Any) -> Any:
    org = os.environ.get("LOOM_CODE_ORG") or pytest.skip("LOOM_CODE_ORG unset: no code repo")
    ns = os.environ.get("LOOM_CODE_NAMESPACE") or pytest.skip("LOOM_CODE_NAMESPACE unset")
    repo = _Repository(org, ns)
    yield repo
    if repo.names:
        ch_client.command(
            "DELETE FROM loom.knowledge_sources WHERE org = {org:String} "
            "AND namespace = {ns:String} AND name IN {names:Array(String)}",
            parameters={"org": org, "ns": ns, "names": repo.names},
        )
        ch_client.command(
            "DELETE FROM loom.code_index_state WHERE org = {org:String} "
            "AND namespace = {ns:String} AND state_key IN {keys:Array(String)}",
            parameters={
                "org": org,
                "ns": ns,
                "keys": [f"knowledge_source:{n}" for n in repo.names],
            },
        )
    for key in repo.keys:
        body = {"org": org, "namespace": ns, "agent": "loom-decisions", "memory_key": key}
        assert _post(control_plane_url, "memory.delete", body).status_code == 200
    for uri in repo.uris:
        body = {"org": org, "namespace": ns, "source_uri": uri}
        assert _post(control_plane_url, "knowledge.delete", body).status_code == 200
    left = _query(
        ch_client,
        "SELECT count() AS n FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri IN {uris:Array(String)} "
        "AND superseded_at IS NULL",
        org=org,
        ns=ns,
        uris=repo.uris or [""],
    )
    assert left == [{"n": 0}]


def _add(url: str, org: str, ns: str, name: str) -> httpx.Response:
    body = {
        "org": org,
        "namespace": ns,
        "name": name,
        "kind": "gdrive",
        "config": CONFIG,
        "credential": "{}",
    }
    return _post(url, "knowledge.source.add", body)


def _remove(url: str, org: str, ns: str, name: str, delete: bool) -> httpx.Response:
    body = {"org": org, "namespace": ns, "name": name, "confirm": name, "delete_documents": delete}
    return _post(url, "knowledge.source.remove", body)


@pytest.mark.parametrize(
    ("delete", "code"), [(True, "SOURCE_DELETE_PENDING"), (False, "SOURCE_DOCUMENTS_KEPT")]
)
def test_a_name_whose_sync_documents_are_live_is_refused(
    control_plane_url: str, ch_client: Any, repository: Any, delete: bool, code: str
) -> None:
    org, ns = repository.org, repository.ns
    name = repository.name()
    seed_source(ch_client, org, ns, name)
    synced = _document(ch_client, repository, name, "worker:knowledge-source-sync")
    _document(ch_client, repository, name, "human:someone")  # a caller's own tagged document
    seen = _post(
        control_plane_url, "knowledge.source.inspect", {"org": org, "namespace": ns, "name": name}
    )
    assert [d["source_uri"] for d in seen.json()["documents"]] == [synced]
    removed = _remove(control_plane_url, org, ns, name, delete)
    assert removed.status_code == 200, removed.text
    assert removed.json()["documents_pending"] == (1 if delete else 0)
    [row] = _query(
        ch_client,
        "SELECT active, pending_delete, credential_enc FROM loom.knowledge_sources FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}",
        org=org,
        ns=ns,
        name=name,
    )
    assert row == {"active": False, "pending_delete": delete, "credential_enc": ""}
    refused = _add(control_plane_url, org, ns, name)
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == code


def test_a_callers_tagged_document_never_holds_a_name(
    control_plane_url: str, ch_client: Any, repository: Any
) -> None:
    org, ns = repository.org, repository.ns
    name = repository.name()
    seed_source(ch_client, org, ns, name)
    _document(ch_client, repository, name, "human:someone")
    removed = _remove(control_plane_url, org, ns, name, True)
    assert removed.json()["documents_pending"] == 0
    # The name is free: the add gets past the name rule to the probe, which the
    # placeholder credential fails.
    out = _add(control_plane_url, org, ns, name)
    assert out.json()["detail"]["code"] == "CREDENTIAL_REFUSED", out.text


FOLDER = CONFIG["folder_ids"][0]
DESIGN = (
    "# {title}\n\n"
    "We build the hash table on the smaller side of the join. "
    "It keeps the table in memory for most queries and avoids a spill.\n"
)


def _drive(file_id: str, title: str) -> httpx.AsyncClient:
    """A shared-folder store holding one native document, every answer written here."""

    def answer(request: httpx.Request) -> httpx.Response:
        # Every listing gets the one file, whatever its query asks for.
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            listed = {
                "id": file_id,
                "name": "Join design",
                "mimeType": "application/vnd.google-apps.document",
                "modifiedTime": "2026-01-01T00:00:00.000Z",
                "webViewLink": f"https://docs.example.com/document/d/{file_id}/edit",
            }
            return httpx.Response(200, json={"files": [listed]})
        if path == f"/drive/v3/files/{file_id}/export":
            return httpx.Response(200, text=DESIGN.format(title=title))
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


@pytest.fixture
async def _ch_connected() -> Any:
    from server.core.ch import get_client
    from server.embedding import embedder

    embedder.reset()
    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


@pytest.mark.asyncio
async def test_a_synced_document_is_mined_into_decision_rows_in_the_same_pass(
    control_plane_url: str,
    repository: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    _ch_connected: Any,
) -> None:
    from server.clients import gdrive
    from server.core.secrets_at_rest import seal
    from server.knowledge.app.source_sync import run_sync

    org, ns, name = repository.org, repository.ns, repository.name()
    file_id = f"1{uuid.uuid4().hex}"
    uri = f"https://docs.example.com/document/d/{file_id}/edit"
    repository.uris.append(uri)
    key = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'
    seed_source(ch_client, org, ns, name, credential=seal("knowledge_sources.credential", key))

    async def _token(account: Any) -> str:
        return "tok"

    # A heading of its own: the decision's key is built from it, and the namespace is shared.
    title = f"Join order {file_id[:8]}"
    client = _drive(file_id, title)
    monkeypatch.setattr(gdrive, "access_token", _token)
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    try:
        result = await run_sync(org=org, namespace=ns, only=name)
        assert (result.changed, result.extracted, result.failed) == (1, 1, 0), result.errors
        rows = _query(
            ch_client,
            "SELECT memory_key, memory_type, agent, user_id, session_id, actor, source_class, "
            "source_resource_id, pinned, confidence, tags FROM loom.memory FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND startsWith(source_resource_id, {rid:String}) AND tombstoned_at IS NULL",
            org=org,
            ns=ns,
            rid=f"knowledge:{ns}/{uri}#",
        )
        repository.keys += [r["memory_key"] for r in rows]
        [row] = rows
        assert row["memory_key"].startswith("decision:")
        assert row["source_resource_id"] == f"knowledge:{ns}/{uri}#{title}"
        assert {
            k: row[k] for k in row if k not in ("memory_key", "source_resource_id", "tags")
        } == {
            "memory_type": "decision",
            "agent": "loom-decisions",
            "user_id": "-",
            "session_id": "-",
            "actor": "worker:knowledge-source-sync",
            "source_class": "derived",
            "pinned": 0,
            "confidence": 0.5,
        }
        assert "decision" in row["tags"] and "source-kind:design_doc" in row["tags"]
        audits = _query(
            ch_client,
            "SELECT actor, subject FROM loom.audit_log WHERE org = {org:String} "
            "AND namespace = {ns:String} AND event_type = 'decision.record' "
            "AND position(subject, {rid:String}) > 0",
            org=org,
            ns=ns,
            rid=uri,
        )
        assert [a["actor"] for a in audits] == ["worker:knowledge-source-sync"]
        body = {"org": org, "namespace": ns}
        listed = _post(control_plane_url, "knowledge.source.list", body)
        [entry] = [e for e in listed.json()["sources"] if e["name"] == name]
        sync = entry["sync"]
        assert (sync["pending_extract"], sync["extracted"], sync["extract_error"]) == (0, 1, "")
        assert sync["last_extracted_at"]
        # The document is unchanged on the next pass: nothing is mined again.
        again = await run_sync(org=org, namespace=ns, only=name)
        assert (again.changed, again.extracted) == (0, 0)
    finally:
        await client.aclose()


def _drive_of(files: dict[str, str]) -> httpx.AsyncClient:
    """A shared-folder store holding native documents, file id -> text, every answer
    written here."""

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            listed = [
                {
                    "id": file_id,
                    "name": f"Page {n}",
                    "mimeType": "application/vnd.google-apps.document",
                    "modifiedTime": f"2026-01-0{n}T00:00:00.000Z",
                    "webViewLink": f"https://docs.example.com/document/d/{file_id}/edit",
                }
                for n, file_id in enumerate(files, start=1)
            ]
            return httpx.Response(200, json={"files": listed})
        file_id = path.split("/")[-2] if path.endswith("/export") else ""
        if file_id in files:
            return httpx.Response(200, text=files[file_id])
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


@pytest.mark.asyncio
async def test_five_pages_under_a_document_bound_of_two(
    control_plane_url: str,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    _ch_connected: Any,
) -> None:
    """Five documents under a per-pass document bound of two take three turns, and the
    source says which bound cut the first two. Each turn runs in this process; the list
    and the search are answered by the server under test, which ran none of them, so
    the reason it answers is the stored one."""
    from server.clients import gdrive
    from server.core.secrets_at_rest import seal
    from server.knowledge.app.source_sync import run_sync
    from server.settings import settings

    org, ns, name = unique_org("kcut"), "team-kcut", "five-pages"
    key = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'
    seed_source(ch_client, org, ns, name, credential=seal("knowledge_sources.credential", key))
    words = {f"1{uuid.uuid4().hex}": f"zyx{uuid.uuid4().hex[:10]}" for _ in range(5)}
    files = {
        file_id: f"# Page of {word}\n\nThe page about {word} says to keep the {word} cache warm.\n"
        for file_id, word in words.items()
    }

    async def _token(account: Any) -> str:
        return "tok"

    client = _drive_of(files)
    monkeypatch.setattr(gdrive, "access_token", _token)
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_pass", 2)
    named = {"org": org, "namespace": ns, "name": name}

    def shown() -> tuple[dict[str, Any], list[str]]:
        """The source's sync block from the list, and the addresses inspect lists."""
        listed = _post(control_plane_url, "knowledge.source.list", {"org": org, "namespace": ns})
        assert listed.status_code == 200, listed.text
        [entry] = [e for e in listed.json()["sources"] if e["name"] == name]
        inspected = _post(control_plane_url, "knowledge.source.inspect", named)
        assert inspected.status_code == 200, inspected.text
        assert inspected.json()["sync"]["cut_reason"] == entry["sync"]["cut_reason"]
        return entry["sync"], [d["source_uri"] for d in inspected.json()["documents"]]

    try:
        first = await run_sync(org=org, namespace=ns, only=name)
        sync, documents = shown()
        assert (first.changed, first.cut, first.cut_reason) == (2, True, "documents"), first.errors
        assert (sync["status"], sync["changed"], len(documents)) == ("ok", 2, 2)
        assert sync["cut_reason"] == "documents"

        second = await run_sync(org=org, namespace=ns, only=name)
        sync, documents = shown()
        assert (second.changed, second.cut_reason) == (2, "documents"), second.errors
        assert (sync["cut_reason"], len(documents)) == ("documents", 4)

        third = await run_sync(org=org, namespace=ns, only=name)
        sync, documents = shown()
        assert third.changed == 1, third.errors
        # The pass may itself be cut by its mining leg; the source's turn ran to its end.
        assert (sync["status"], sync["cut_reason"], len(documents)) == ("ok", "", 5)
        for file_id, word in words.items():
            found = _post(
                control_plane_url,
                "knowledge.search",
                {"org": org, "namespace": ns, "query": word, "top_k": 5},
            )
            assert found.status_code == 200, found.text
            top = found.json()["results"][0]
            assert top["source_uri"] == f"https://docs.example.com/document/d/{file_id}/edit"
    finally:
        await client.aclose()
