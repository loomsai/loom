"""Source worker setup answers only a collection administrator, for an account link or
the approved profiles a collection member, or for a worker source a collection writer,
and refuses with a status that says nothing about the collection's approvals, accounts
or sources.

A writer is refused the administrator operations and a viewer the source operations by
the role gate, and a token bounded below the namespace every operation by the read-scope
gate. A service token is not a personal protected sign-in, and the caller check runs
before the deployment's provision is consulted, so it gets `denied` whether or not the
server has a worker routes file, never `unavailable`, a profile, a generation, a
connection, a preview or a source. Needs a server that enforces auth; skips otherwise.

The `loom knowledge source worker-*` commands, run as subprocesses, are answered when a
person reads their output at a terminal and refused when it is piped, and a piped
`ingest-transcript` is refused with nothing stored. Those cases also need mirrored
sources on, and the preview and registration the bundled worker fixture
(`LOOM_TEST_SOURCE_WORKER_HARNESS` names its `harness.json`); each skips otherwise.

`knowledge.source.worker_resources` lists and searches a person's own account through
that fixture and stores nothing, and `knowledge.source.worker_capabilities` reads what
the server behind it supports; their cases need the fixture too, and those that read the
server's Postgres sessions need `LOOM_PG_DSN`.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import pty
import statistics
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.settings import settings
from tests.integration._resources import past_rate_limit_sync, unique_org
from tests.unit.cli_declaration_cases import HINT

_SOURCE = {
    "name": "handbook",
    "worker_id": str(uuid.uuid4()),
    "profile_digest": "a" * 64,
    "connection_id": str(uuid.uuid4()),
    "mode": "live",
    "selection": [{"type": "resource", "id": "doc:one"}],
}
_BODIES = {
    "knowledge.source.worker_accounts": {},
    "knowledge.source.worker_capabilities": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "connection_id": str(uuid.uuid4()),
    },
    "knowledge.source.worker_profiles": {},
    "knowledge.source.worker_approve": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "modes": ["live"],
        "expected_generation": "0",
    },
    "knowledge.source.worker_disconnect": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
    },
    "knowledge.source.worker_enroll": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "connection_id": str(uuid.uuid4()),
        "connection_generation": "1",
    },
    "knowledge.source.worker_preview": _SOURCE,
    "knowledge.source.worker_register": {**_SOURCE, "fingerprint": "a" * 64, "evidence": "x"},
    "knowledge.source.worker_resources": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "connection_id": str(uuid.uuid4()),
    },
}
_ADMIN_OPS = ["knowledge.source.worker_approve", "knowledge.source.worker_profiles"]
# The operations a writer calls for a source on their own account.
_SOURCE_OPS = [
    "knowledge.source.worker_preview",
    "knowledge.source.worker_register",
    "knowledge.source.worker_resources",
]
# Whatever a refused answer carries, none of these.
_ANSWER_FIELDS = (
    "profiles",
    "approval_generation",
    "connection_id",
    "connection_generation",
    "fingerprint",
    "evidence",
    "source_id",
    "name",
    "items",
    "next_cursor",
    "complete",
    "listing",
    "search",
    "revisions",
    "removal_evidence",
    "subscriptions",
    "list_changes",
    "complete_enumeration",
    "document_permissions",
)


def _call(base: str, token: str, op: str, org: str, namespace: str) -> httpx.Response:
    body = {"org": org, "namespace": namespace, **_BODIES[op]}
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


@pytest.fixture
def scope(control_plane_url: str) -> tuple[str, str]:
    if (
        httpx.post(f"{control_plane_url}/v1/insights.catalog", json={}, timeout=30).status_code
        != 401
    ):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    return unique_org("worker-setup"), f"docs-{uuid.uuid4().hex[:8]}"


@pytest.mark.parametrize("op", _ADMIN_OPS)
def test_a_writer_is_refused_by_the_role_gate(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    assert _call(control_plane_url, token, op, org, namespace).status_code == 403


@pytest.mark.parametrize("op", sorted(_BODIES))
def test_an_administrator_without_a_protected_session_learns_nothing(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    r = _call(control_plane_url, token, op, org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not any(body.get(field) for field in _ANSWER_FIELDS), body


@pytest.mark.parametrize("op", _SOURCE_OPS)
def test_a_viewer_is_refused_a_worker_source_by_the_role_gate(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    assert _call(control_plane_url, token, op, org, namespace).status_code == 403


@pytest.mark.parametrize("op", _SOURCE_OPS)
def test_a_writer_without_a_protected_session_registers_nothing(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    r = _call(control_plane_url, token, op, org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not any(body.get(field) for field in _ANSWER_FIELDS), body
    listed = httpx.post(
        f"{control_plane_url}/v1/knowledge.source.list",
        json={"org": org, "namespace": namespace},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["sources"] == [], listed.text


def test_a_viewer_without_a_protected_session_sees_no_profile_or_account(
    control_plane_url: str, mint_test_token, scope: tuple[str, str]
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    r = _call(control_plane_url, token, "knowledge.source.worker_accounts", org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not body.get("profiles") and not body.get("next_page"), body


def test_a_viewer_without_a_protected_session_links_no_account(
    control_plane_url: str, mint_test_token, scope: tuple[str, str]
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    r = _call(control_plane_url, token, "knowledge.source.worker_enroll", org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not body.get("connection_id") and not body.get("connection_generation"), body


@pytest.mark.parametrize("op", sorted(_BODIES))
@pytest.mark.parametrize("scope_claim", [{"read_user_id": "u1"}, {"read_scope": "own_user"}])
def test_a_token_bounded_below_the_namespace_is_refused(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str, scope_claim
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"], **scope_claim)
    r = _call(control_plane_url, token, op, org, namespace)
    assert r.status_code == 403, r.text


# ---- the `loom` commands, run as a person would and as a pipeline would --------------
# A server that enforces auth and has mirrored sources on answers worker setup only to a
# call that declares session protection. The commands run as subprocesses: standard
# output on a pseudo-terminal is a person reading it, a pipe is anything else.

# What decides a declaration besides the output: the test sets none of them.
_DECIDING = ("LOOM_SESSION_PROTECTION", "LOOM_CLIENT_ID", "LOOM_API_KEY", "LOOM_API_KEY_FILE")
_DECLARED = {"X-Loom-Session-Protection": "v1"}
_HARNESS = "LOOM_TEST_SOURCE_WORKER_HARNESS"


def _drain(fd: int, into: list[bytes]) -> None:
    """Everything written to the terminal `fd` leads, until its last writer closes it."""
    while True:
        try:
            chunk = os.read(fd, 65536)
        except OSError:  # Linux answers EIO once the other end is closed
            return
        if not chunk:
            return
        into.append(chunk)


def _loom(argv: list[str], home: Path, *, terminal: bool) -> tuple[int, str, str]:
    """Run `loom <argv>` with an empty home: (exit code, standard output, standard
    error). With `terminal`, standard output is a pseudo-terminal; standard error is a
    pipe either way."""
    env = {name: value for name, value in os.environ.items() if name not in _DECIDING}
    env["HOME"] = str(home)
    command = [sys.executable, "-m", "server.cli", *argv]
    if not terminal:
        done = subprocess.run(
            command,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=180,
            check=False,
        )
        return done.returncode, done.stdout.decode(), done.stderr.decode()
    lead, follow = pty.openpty()
    try:
        process = subprocess.Popen(
            command, stdout=follow, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env
        )
    finally:
        os.close(follow)
    written: list[bytes] = []
    reader = threading.Thread(target=_drain, args=(lead, written))
    reader.start()
    try:
        _, err = process.communicate(timeout=180)
    finally:
        process.kill()
        reader.join()
        os.close(lead)
    return process.returncode, b"".join(written).decode().replace("\r\n", "\n"), err.decode()


def _identity(ch_client: Any, org: str, subject: str) -> None:
    """The directory contact a personal sign-in resolves through, as a trusted input."""
    ch_client.insert(
        "loom.namespaces",
        [[org, f"identity-{subject}", subject, f"{subject}@example.test", "", True]],
        column_names=[
            "org",
            "namespace",
            "owner_email",
            "contact_email",
            "password_hash",
            "active",
        ],
    )


def _person(mint_test_token: Any, org: str, namespaces: list[str], role: str, subject: str) -> str:
    """A person's own sign-in with a session id, which worker setup requires."""
    return str(
        mint_test_token(
            org=org,
            namespaces=namespaces,
            roles=[role],
            subject=subject,
            is_service_account=False,
            session_id=uuid.uuid4().hex,
        )
    )


@pytest.fixture
def mirrored(control_plane_url: str, mint_test_token: Any, scope: tuple[str, str]) -> None:
    """Skip unless the server has mirrored sources on: it then refuses an undeclared
    session-content call before reading its body."""
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    refused = httpx.post(
        f"{control_plane_url}/v1/conversation.append",
        json={},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    detail = refused.json().get("detail")
    code = detail.get("code") if isinstance(detail, dict) else ""
    if (refused.status_code, code) != (409, "SESSION_PROTECTION_REQUIRED"):
        pytest.skip("needs a server with LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED=true")


def _accounts(base: str, token: str, namespace: str) -> list[str]:
    command = ["knowledge", "source", "worker-accounts", "--namespace", namespace]
    return [*command, "--server-url", base, "--token", token]


@pytest.mark.usefixtures("mirrored")
def test_the_cli_lists_worker_accounts_for_a_person(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    scope: tuple[str, str],
    tmp_path: Path,
) -> None:
    """Fails when a person's `worker-accounts` at a terminal is answered `denied` (the
    command sent no declaration), when the same command with its output piped is
    answered anything else (a pipe declared), or when the piped refusal does not say why.
    A terminal on standard error alone must not declare, so it is a pipe here."""
    org, namespace = scope
    _identity(ch_client, org, "erin")
    token = _person(mint_test_token, org, [namespace], "admin", "erin")
    argv = _accounts(control_plane_url, token, namespace)

    code, out, err = _loom(argv, tmp_path, terminal=True)
    answer = json.loads(out)
    # `ok` where a worker is provisioned, `unavailable` where none is.
    assert answer["status"] in ("ok", "unavailable"), (answer, err)
    assert code == (0 if answer["status"] == "ok" else 1)
    assert HINT not in err

    code, out, err = _loom(argv, tmp_path, terminal=False)
    assert code == 1 and json.loads(out)["status"] == "denied", (out, err)
    assert err.splitlines() == ["knowledge.source.worker_accounts → denied", HINT]


def _messages(ch_client: Any, org: str, namespace: str, threads: list[str]) -> dict[str, int]:
    """The stored messages of each of `threads`, by thread."""
    rows = ch_client.query(
        "SELECT thread_id, count() FROM loom.conversations WHERE org = {org:String} "
        "AND namespace = {ns:String} AND thread_id IN {threads:Array(String)} GROUP BY thread_id",
        parameters={"org": org, "ns": namespace, "threads": threads},
    ).result_rows
    return {str(thread): int(n) for thread, n in rows}


@pytest.mark.usefixtures("mirrored")
def test_piped_calls_are_all_refused_once_the_deployment_latch_is_on(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    scope: tuple[str, str],
    tmp_path: Path,
) -> None:
    """Twenty `ingest-transcript` runs at once, output piped, beside `worker-accounts`
    runs at a terminal. Fails when one transcript run is admitted or stores a message
    (the command declared, or the gate let an undeclared call through under load), or
    when a terminal run among them is refused. A declared write to a thread of its own
    lands first, so the empty threads are read from a table that shows a stored one."""
    org, namespace = scope
    _identity(ch_client, org, "erin")
    person = _person(mint_test_token, org, [namespace], "admin", "erin")
    writer = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    transcript = tmp_path / "chat.json"
    transcript.write_text(json.dumps([{"role": "user", "content": "hello"}]), encoding="utf-8")
    threads = [f"piped-{i}-{uuid.uuid4().hex[:8]}" for i in range(20)]
    sentinel = f"declared-{uuid.uuid4().hex[:8]}"

    def declared(token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        answer = httpx.post(
            f"{control_plane_url}/v1/{op}",
            json={"org": org, "namespace": namespace, **body},
            headers={"Authorization": f"Bearer {token}", **_DECLARED},
            timeout=30,
        )
        assert answer.status_code == 200, answer.text
        return dict(answer.json())

    # The namespace records conversations, so only the gate keeps a transcript out.
    admin = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    declared(admin, "conversation.set_logging", {"enabled": True})
    turn = {"agent": "cli", "thread_id": sentinel, "msg_id": "m1", "role": "user"}
    landed = declared(writer, "conversation.append", {**turn, "content": "hello"})
    assert landed["stored"] is True, landed

    def ingest(thread: str) -> tuple[int, str, str]:
        argv = ["ingest-transcript", "--file", str(transcript), "--namespace", namespace]
        argv += ["--org", org, "--thread-id", thread]
        return _loom(
            [*argv, "--server-url", control_plane_url, "--token", writer], tmp_path, terminal=False
        )

    def accounts(_: int) -> tuple[int, str, str]:
        return _loom(_accounts(control_plane_url, person, namespace), tmp_path, terminal=True)

    with ThreadPoolExecutor(max_workers=24) as pool:
        ingests = [pool.submit(ingest, thread) for thread in threads[:10]]
        listed = [pool.submit(accounts, i) for i in range(4)]
        ingests += [pool.submit(ingest, thread) for thread in threads[10:]]
        refused = [run.result() for run in ingests]
        answered = [run.result() for run in listed]

    for code, out, err in refused:
        assert code == 6 and out == "", (code, out, err)
        assert "HTTP 409 SESSION_PROTECTION_REQUIRED" in err, err
    for _, out, err in answered:
        assert json.loads(out)["status"] in ("ok", "unavailable"), (out, err)
    assert _messages(ch_client, org, namespace, [sentinel, *threads]) == {sentinel: 1}


@pytest.mark.usefixtures("mirrored")
def test_the_cli_previews_with_save_and_registers_at_a_terminal(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, tmp_path: Path
) -> None:
    """With the bundled worker fixture serving one of its orgs: a person previews a
    selection with `--resource` and `--save`, then registers it from the saved file,
    both at a terminal and with no redirect between them. Fails when either command is
    refused there, when the saved file is not the one the registration accepts, or when
    the summary prints the preview's fingerprint or evidence. Skips where the server
    has no worker profile provisioned for the fixture."""
    from bench.source_worker_copies import admin_name, collection_name, resource_id

    path = os.environ.get(_HARNESS) or pytest.skip(f"needs {_HARNESS} (the worker fixture's file)")
    harness = json.loads(Path(path).read_text(encoding="utf-8"))
    org, worker_id = harness["orgs"][0], harness["worker_id"]
    account = next(a for a in harness["accounts"] if a["org"] == org and a["kind"] == "resource")
    namespace, owner = collection_name(account["collection"]), account["owner"]
    digest = harness["profiles"]["resource"]
    for subject in (admin_name(0), owner):
        _identity(ch_client, org, subject)
    admin = _person(mint_test_token, org, ["*"], "org_admin", admin_name(0))
    member = _person(mint_test_token, org, [namespace], "writer", owner)

    def call(token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        return httpx.post(
            f"{control_plane_url}/v1/{op}",
            json={"org": org, "namespace": namespace, **body},
            headers={"Authorization": f"Bearer {token}", **_DECLARED},
            timeout=60,
        )

    # A collection an earlier run of the same fixture made is kept; the grant repeats.
    call(admin, "collection.create", {})
    granted = call(admin, "grants.create", {"subject": owner, "role": "writer"})
    assert granted.status_code == 200, granted.text
    listed = call(admin, "knowledge.source.worker_profiles", {}).json()
    assert listed["status"] in ("ok", "unavailable"), listed
    offered = {(p["worker_id"], p["profile_digest"]): p for p in listed.get("profiles") or []}
    profile = offered.get((worker_id, digest))
    if profile is None:
        pytest.skip("the server has no worker profile provisioned for the fixture")
    setup = {"worker_id": worker_id, "profile_digest": digest}
    # An approval replaces the stored one, so it keeps what the collection approves.
    approval = {
        "modes": sorted({*profile["approved_modes"], "live"}),
        "team_access": profile["approved_team_access"],
        "expected_generation": profile["approval_generation"],
    }
    approved = call(admin, "knowledge.source.worker_approve", {**setup, **approval}).json()
    assert approved["status"] == "ok", approved
    link = {"connection_id": account["connection_id"], "connection_generation": "1"}
    enrolled = call(member, "knowledge.source.worker_enroll", {**setup, **link}).json()
    assert enrolled["status"] == "ok", enrolled

    name = f"cli{uuid.uuid4().hex[:8]}"
    source = ["--namespace", namespace, "--name", name, "--worker-id", worker_id]
    source += ["--profile-digest", digest, "--connection-id", account["connection_id"]]
    source += ["--mode", "live", "--resource", resource_id("resource", 0, 0)]
    source += ["--server-url", control_plane_url, "--token", member]
    saved = tmp_path / "preview.json"

    preview = ["knowledge", "source", "worker-preview", *source, "--save", str(saved)]
    code, out, err = _loom(preview, tmp_path, terminal=True)
    assert code == 0, (out, err)
    assert out.splitlines()[0] == "status: ok" and out.splitlines()[-1] == f"saved: {saved}"
    answer = json.loads(saved.read_text(encoding="utf-8"))
    assert answer["status"] == "ok" and answer["selected"] == 1
    assert answer["fingerprint"] not in out and answer["evidence"] not in out
    assert saved.stat().st_mode & 0o777 == 0o600

    register = ["knowledge", "source", "worker-register", *source, "--preview-file", str(saved)]
    code, out, err = _loom(register, tmp_path, terminal=True)
    assert code == 0, (out, err)
    registered = json.loads(out)
    assert registered["status"] == "ok" and registered["source_id"], registered
    sources = httpx.post(
        f"{control_plane_url}/v1/knowledge.source.list",
        json={"org": org, "namespace": namespace},
        headers={"Authorization": f"Bearer {member}", **_DECLARED},
        timeout=30,
    ).json()["sources"]
    assert name in [s["name"] for s in sources], sources


# ---- a person's own account, listed and searched -------------------------------------
# The worker fixture's resource upstream lists five resources in pages of three, and its
# mapped upstream finds them by title through the mapped profile's search tool.

_OP = "knowledge.source.worker_resources"


@dataclass
class _Linked:
    """A new collection of the fixture's org: its administrator, and a writer whose
    resource account and mapped account are linked under the collection's approval."""

    base: str
    harness: dict[str, Any]
    org: str
    namespace: str
    admin: str
    member: str
    owner: str
    setup: dict[str, dict[str, str]]  # kind -> worker_id, profile_digest, connection_id
    live: bool = True  # false when an account of `once` was disconnected by an earlier run

    def call(self, token: str, op: str, body: dict[str, Any], *, declared: bool = True) -> Any:
        headers = {"Authorization": f"Bearer {token}", **(_DECLARED if declared else {})}
        answer = past_rate_limit_sync(
            lambda: httpx.post(
                f"{self.base}/v1/{op}",
                json={"org": self.org, "namespace": self.namespace, **body},
                headers=headers,
                timeout=60,
            )
        )
        assert answer.status_code == 200, answer.text
        return answer.json()

    def resources(self, kind: str = "resource", token: str | None = None, **fields: Any) -> Any:
        return self.call(token or self.member, _OP, {**self.setup[kind], **fields})

    def capabilities(self, kind: str = "resource", token: str | None = None, **fields: Any) -> Any:
        return self.call(token or self.member, _CAPABILITIES, {**self.setup[kind], **fields})


@pytest.fixture
def linked(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, mirrored: None
) -> Callable[..., _Linked]:
    """`linked(index, kinds)` is the fixture's collection `index` with its owner's
    accounts of `kinds` linked. An account links in one collection, so the collection is
    the fixture's own and a run after another finds it set up. Skips without the
    fixture, or where the server provisions none of it."""
    from bench.source_worker_copies import admin_name, collection_name

    path = os.environ.get(_HARNESS) or pytest.skip(f"needs {_HARNESS} (the worker fixture's file)")
    harness = json.loads(Path(path).read_text(encoding="utf-8"))
    org, worker_id = harness["orgs"][0], harness["worker_id"]

    def make(
        index: int = 0, kinds: tuple[str, ...] = ("resource", "mapped"), *, once: bool = False
    ) -> _Linked:
        accounts = {
            a["kind"]: a for a in harness["accounts"] if (a["org"], a["collection"]) == (org, index)
        }
        assert accounts, f"the fixture has no collection {index}: prepare it with more"
        owner, namespace = accounts["resource"]["owner"], collection_name(index)
        for subject in (admin_name(0), owner):
            _identity(ch_client, org, subject)
        admin = _person(mint_test_token, org, ["*"], "org_admin", admin_name(0))
        member = _person(mint_test_token, org, [namespace], "writer", owner)
        found = _Linked(control_plane_url, harness, org, namespace, admin, member, owner, {})
        found.call(admin, "collection.create", {})
        found.call(admin, "grants.create", {"subject": owner, "role": "writer"})
        listed = found.call(admin, "knowledge.source.worker_profiles", {})
        offered = {(p["worker_id"], p["profile_digest"]): p for p in listed.get("profiles") or []}
        for kind in kinds:
            profile = {"worker_id": worker_id, "profile_digest": harness["profiles"][kind]}
            stored = offered.get((worker_id, profile["profile_digest"]))
            if stored is None:
                pytest.skip("the server has no worker profile provisioned for the fixture")
            # An approval replaces the stored one, so it keeps what the collection approves.
            approval = {
                "modes": sorted({*stored["approved_modes"], "live"}),
                "team_access": stored["approved_team_access"],
                "expected_generation": stored["approval_generation"],
            }
            approved = found.call(admin, "knowledge.source.worker_approve", profile | approval)
            assert approved["status"] == "ok", approved
            connection = accounts[kind]["connection_id"]
            link = {"connection_id": connection, "connection_generation": "1"}
            enrolled = found.call(member, "knowledge.source.worker_enroll", profile | link)
            # A disconnected account never links again at its generation, so a case that
            # disconnects one (`once`) finds it `denied` on a later run over the same fixture.
            assert enrolled["status"] in (("ok", "denied") if once else ("ok",)), enrolled
            found.live = found.live and enrolled["status"] == "ok"
            found.setup[kind] = profile | {"connection_id": connection}
        return found

    return make


@contextmanager
def _account_fault(linked: _Linked, fault: str, target: str = "listing") -> Iterator[None]:
    """The fixture's fault for the owner's resource account, written for the block
    alone: for every `listing`, or for the `opening` of every session, which is all a
    capability read waits on. One test at a time holds the faults file."""
    path = Path(linked.harness["faults_file"])
    key = f"urn:capacity:{target}:" + linked.setup["resource"]["connection_id"]
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path.write_text(json.dumps({key: fault}), encoding="utf-8")
        try:
            yield
        finally:
            path.unlink()


def _open_transactions() -> int:
    """The other client sessions of the server's Postgres database that are inside a
    transaction or a statement now."""
    import asyncpg

    async def read() -> int:
        conn = await asyncpg.connect(os.environ["LOOM_PG_DSN"])
        try:
            return int(
                await conn.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND pid <> pg_backend_pid() AND backend_type = 'client backend' "
                    "AND xact_start IS NOT NULL"
                )
            )
        finally:
            await conn.close()

    return asyncio.run(read())


def _sampled_while(running: Callable[[], bool]) -> list[int]:
    """`_open_transactions` read again and again while `running()`: a session held in a
    transaction for the wait shows in every late sample."""
    samples = []
    while running():
        samples.append(_open_transactions())
    return samples


def test_resources_lists_the_callers_own_account(linked: Callable[..., _Linked]) -> None:
    """Fails when the listing is not the account's five resources in two pages joined by
    the cursor, when an item carries anything but an id and a title, or when a page that
    is not the last reads as complete."""
    from bench.source_worker_copies import resource_id

    account = linked(0)
    first = account.resources()
    assert first["status"] == "ok" and first["mirrored"] is True, first
    assert first["next_cursor"] and first["complete"] is False, first
    second = account.resources(cursor=first["next_cursor"])
    assert second["status"] == "ok" and second["next_cursor"] is None, second
    assert second["complete"] is True, second
    items = first["items"] + second["items"]
    assert all(set(item) == {"id", "title"} and item["title"] for item in items), items
    assert [item["id"] for item in items] == [resource_id("resource", 0, n) for n in range(5)]
    assert (len(first["items"]), len(second["items"])) == (3, 2)
    # A cursor the upstream did not issue is the worker's refusal, never a page.
    forged = account.resources(cursor="not-a-cursor")
    assert forged["status"] != "ok" and forged["items"] == [], forged


def test_a_query_searches_and_no_query_lists(linked: Callable[..., _Linked]) -> None:
    """Fails when a query reaches a profile with no search tool, when a listing reaches a
    server read through a mapped tool, or when a search without a cursor reads complete."""
    from bench.source_worker_copies import resource_id

    account = linked(0)
    found = account.resources("mapped", query="  R0003 ")
    assert found["status"] == "ok" and found["complete"] is False, found
    assert [item["id"] for item in found["items"]] == [resource_id("mapped", 0, 3)]
    assert account.resources("mapped")["status"] == "unsupported"
    assert account.resources("resource", query="r0003")["status"] == "unsupported"
    assert account.resources("resource")["status"] == "ok"
    nothing = account.resources("mapped", query="no such document")
    assert (nothing["status"], nothing["items"]) == ("ok", []), nothing


def test_another_members_connection_is_denied(
    linked: Callable[..., _Linked], mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a second writer of the collection lists through the first writer's
    connection, or when that refusal differs in any field from a connection that does
    not exist."""
    account = linked(0)
    other = next(a["owner"] for a in account.harness["accounts"] if a["owner"] != account.owner)
    _identity(ch_client, account.org, other)
    account.call(account.admin, "grants.create", {"subject": other, "role": "writer"})
    second = _person(mint_test_token, account.org, [account.namespace], "writer", other)
    assert account.resources()["status"] == "ok"
    theirs = account.resources(token=second)
    missing = account.resources(token=second, connection_id=str(uuid.uuid4()))
    assert (
        theirs
        == missing
        == {
            "mirrored": True,
            "status": "denied",
            "items": [],
            "next_cursor": None,
            "complete": False,
        }
    )


def test_a_listing_writes_no_document_no_source_and_no_title_in_an_event(
    linked: Callable[..., _Linked], ch_client: Any
) -> None:
    """Fails when a listing or a search adds a document or a source to the collection,
    or when the call's ledger row holds an id, a title, the query or the cursor. A
    document added first shows the lists read a collection that takes writes."""
    account = linked(0)
    account.call(
        account.admin,
        "knowledge.add",
        {"source_uri": "doc://sentinel", "title": "Sentinel", "content": "A sentinel document."},
    )

    def stored() -> tuple[list[str], list[str]]:
        documents = account.call(account.admin, "knowledge.list", {})["rows"]
        sources = account.call(account.admin, "knowledge.source.list", {})["sources"]
        return sorted(d["source_uri"] for d in documents), sorted(s["name"] for s in sources)

    before = stored()
    assert "doc://sentinel" in before[0], before
    began = datetime.now(UTC)
    listed = account.resources()
    searched = account.resources("mapped", query="r0003")
    assert (listed["status"], searched["status"]) == ("ok", "ok")
    assert stored() == before

    def events() -> list[dict[str, str]]:
        # A marked call's row is kept apart from the unmarked ones; both tables are read.
        found = []
        for table in ("loom.agent_events", "loom.agent_events_private"):
            rows = ch_client.query(
                f"SELECT args, memory_key FROM {table} WHERE org = {{org:String}} "
                "AND namespace = {ns:String} AND operation = {op:String} "
                "AND kind = 'request' AND ts >= {began:DateTime64(3)}",
                parameters={"org": account.org, "ns": account.namespace, "op": _OP, "began": began},
            ).result_rows
            found += [dict(args) | {"memory_key": key} for args, key in rows]
        return found

    deadline = time.monotonic() + 30
    while len(rows := events()) < 2 and time.monotonic() < deadline:
        time.sleep(0.2)
    assert len(rows) >= 2, rows
    told = [item[field] for item in listed["items"] + searched["items"] for field in item]
    for row in rows:
        assert row["out_status"] == "ok", row
        text = json.dumps(row).lower()
        for private in (*told, "r0003", "capacity document", "urn:capacity"):
            assert private.lower() not in text, (private, row)
        assert not any(name in key for key in row for name in ("query", "cursor", "item")), row


def test_a_revoked_account_does_not_list(linked: Callable[..., _Linked]) -> None:
    """Fails when an account its owner disconnected still lists."""
    account = linked(1, ("mapped",), once=True)
    if account.live:
        assert account.resources("mapped", query="r0001")["status"] == "ok"
        profile = {k: v for k, v in account.setup["mapped"].items() if k != "connection_id"}
        gone = account.call(account.member, "knowledge.source.worker_disconnect", profile)
        assert gone["status"] == "ok", gone
    answer = account.resources("mapped", query="r0001")
    assert (answer["status"], answer["items"]) == ("denied", []), answer


def test_the_answer_is_marked_and_refused_without_a_declaration(
    linked: Callable[..., _Linked],
) -> None:
    """Fails when a declared listing lacks the server's mark, or when the same call
    without a declaration is answered anything but `denied` with no item."""
    account = linked(0)
    declared = account.resources()
    assert declared["status"] == "ok" and declared["mirrored"] is True, declared
    undeclared = account.call(account.member, _OP, account.setup["resource"], declared=False)
    assert undeclared["status"] == "denied" and undeclared["items"] == [], undeclared
    assert undeclared["next_cursor"] is None and "mirrored" not in undeclared, undeclared


def test_a_failing_upstream_is_unavailable_and_a_slow_one_holds_no_postgres_connection(
    linked: Callable[..., _Linked],
) -> None:
    """Fails when an upstream that answers 503 reads as anything but `unavailable`, or
    when a Postgres session of the server stays inside a transaction while a listing
    waits on a slow upstream."""
    os.environ.get("LOOM_PG_DSN") or pytest.skip("needs LOOM_PG_DSN (the server's Postgres)")
    account = linked(1, ("resource",))
    with _account_fault(account, "unavailable"):
        down = account.resources()
    assert (down["status"], down["items"]) == ("unavailable", []), down
    with _account_fault(account, "slow"), ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(account.resources)
        samples = _sampled_while(lambda: not waiting.done())
        answer = waiting.result()
    assert answer["status"] == "ok", answer
    # Taken while the worker held the request: a held transaction is in each of them.
    late = samples[len(samples) // 2 :]
    assert late and 0 in late, samples


def _fifty_against_four_slots(
    account: _Linked, read: Callable[[], Any], words: tuple[str, ...], target: str
) -> None:
    """Fifty calls of `read` on one account at once, each held by the fixture's `slow`
    fault on `target`, with a live read of the same account sent while they wait. A
    refused answer holds none of `words`."""
    from bench.source_worker_copies import resource_id

    # A live source on the same account, for the read sent during the burst.
    name, document = f"burst{uuid.uuid4().hex[:8]}", resource_id("resource", 0, 0)
    source = account.setup["resource"] | {
        "name": name,
        "mode": "live",
        "selection": [{"type": "resource", "id": document}],
    }
    previewed = account.call(account.member, "knowledge.source.worker_preview", source)
    assert previewed["status"] == "ok", previewed
    evidence = {"fingerprint": previewed["fingerprint"], "evidence": previewed["evidence"]}
    registered = account.call(account.member, "knowledge.source.worker_register", source | evidence)
    assert registered["status"] == "ok", registered

    def timed() -> tuple[str, float]:
        began = time.monotonic()
        answer = read()
        assert answer["status"] == "ok" or not any(answer.get(word) for word in words), answer
        return answer["status"], time.monotonic() - began

    with _account_fault(account, "slow", target), ThreadPoolExecutor(max_workers=51) as pool:
        calls: list[Future[tuple[str, float]]] = [pool.submit(timed) for _ in range(50)]
        waiting = not all(call.done() for call in calls)
        live_read = {"name": name, "resource_id": document}
        reading = pool.submit(account.call, account.member, "knowledge.source.live", live_read)
        samples = _sampled_while(lambda: not all(call.done() for call in calls))
        answers, live = [call.result() for call in calls], reading.result()
    account.call(account.member, "knowledge.source.remove", {"name": name, "confirm": name})
    admits = int(account.harness["worker"]["concurrent_per_org"])
    assert waiting and live["status"] in ("ok", *(("overloaded",) if admits <= 4 else ())), live
    statuses = [status for status, _ in answers]
    assert set(statuses) == {"ok", "overloaded"}, statuses
    budget_s = 8.0 * settings.latency_budget_multiplier
    assert statistics.median(seconds for _, seconds in answers) <= budget_s, answers
    late = samples[len(samples) // 2 :]
    assert late and 0 in late, samples
    # The slots are free again once the burst has ended.
    assert read()["status"] == "ok"


def test_fifty_listings_against_four_slots(linked: Callable[..., _Linked]) -> None:
    """Fifty listings of one account at once, each held by a slow upstream. Fails when a
    call is answered anything but `ok` or `overloaded`, when none is refused (the four
    slots do not bound them) or none answered, when the median call outlasts the
    operation's budget, when a live read sent while they wait is not answered (a listing
    took a live read's slot), or when a Postgres session stays inside a transaction
    while they wait. The worker admits a bounded number of an org's requests at once,
    listings and reads alike, so the live read needs a fixture prepared with
    `--concurrent-per-org` above the four listings in flight; one at four or less may
    refuse it `overloaded` itself."""
    os.environ.get("LOOM_PG_DSN") or pytest.skip("needs LOOM_PG_DSN (the server's Postgres)")
    account = linked(1, ("resource",))
    _fifty_against_four_slots(account, account.resources, ("items",), "listing")


# ---- what the server behind a person's own account supports --------------------------
# The fixture's resource upstream advertises resources and their subscriptions, and its
# mapped upstream lists the profile's read tool and search tool.

_CAPABILITIES = "knowledge.source.worker_capabilities"
_UNSUPPORTED = dict.fromkeys(
    (
        "listing",
        "search",
        "revisions",
        "removal_evidence",
        "subscriptions",
        "list_changes",
        "complete_enumeration",
        "document_permissions",
    ),
    "unsupported",
)
_NO_WORDS: dict[str, Any] = dict.fromkeys(_UNSUPPORTED)


def test_capabilities_of_the_callers_own_account(
    linked: Callable[..., _Linked], mint_test_token: Any
) -> None:
    """Fails when either profile's eight words are not the ones its server and mapping
    give, when a key is missing or added, when the answer is marked as text of a private
    source, or when the same person's viewer token is refused."""
    account = linked(0)
    resource = _UNSUPPORTED | {
        "listing": "supported",
        "subscriptions": "supported",
        "complete_enumeration": "unknown",
    }
    assert account.capabilities() == {"status": "ok"} | resource
    mapped = account.capabilities("mapped")
    assert mapped == {"status": "ok"} | _UNSUPPORTED | {"search": "supported"}
    # The words agree with what a listing and a search of the same accounts answer.
    assert account.resources()["status"] == "ok"
    assert account.resources("mapped")["status"] == "unsupported"
    viewer = _person(mint_test_token, account.org, [account.namespace], "viewer", account.owner)
    assert account.capabilities(token=viewer) == {"status": "ok"} | resource


def test_capabilities_of_another_members_connection_are_denied(
    linked: Callable[..., _Linked], mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a second member of the collection reads through the first member's
    connection, or when that refusal differs in any field from a connection that does
    not exist."""
    account = linked(0)
    other = next(a["owner"] for a in account.harness["accounts"] if a["owner"] != account.owner)
    _identity(ch_client, account.org, other)
    account.call(account.admin, "grants.create", {"subject": other, "role": "writer"})
    second = _person(mint_test_token, account.org, [account.namespace], "writer", other)
    assert account.capabilities()["status"] == "ok"
    theirs = account.capabilities(token=second)
    missing = account.capabilities(token=second, connection_id=str(uuid.uuid4()))
    assert theirs == missing == {"status": "denied"} | _NO_WORDS


def test_a_capability_read_stores_nothing(linked: Callable[..., _Linked], ch_client: Any) -> None:
    """Fails when a capability read adds a document, a source or an account to the
    collection, or when the call's ledger row holds one of the eight words. A document
    added first shows the lists read a collection that takes writes."""
    account = linked(0)
    account.call(
        account.admin,
        "knowledge.add",
        {"source_uri": "doc://sentinel", "title": "Sentinel", "content": "A sentinel document."},
    )

    def stored() -> tuple[list[str], list[str], Any]:
        documents = account.call(account.admin, "knowledge.list", {})["rows"]
        sources = account.call(account.admin, "knowledge.source.list", {})["sources"]
        accounts = account.call(account.member, "knowledge.source.worker_accounts", {})
        return (
            sorted(d["source_uri"] for d in documents),
            sorted(s["name"] for s in sources),
            accounts["profiles"],
        )

    before = stored()
    assert "doc://sentinel" in before[0] and before[2], before
    began = datetime.now(UTC)
    answers = [account.capabilities(), account.capabilities("mapped")]
    assert [answer["status"] for answer in answers] == ["ok", "ok"]
    assert stored() == before

    def events() -> list[dict[str, str]]:
        found = []
        for table in ("loom.agent_events", "loom.agent_events_private"):
            rows = ch_client.query(
                f"SELECT args FROM {table} WHERE org = {{org:String}} "
                "AND namespace = {ns:String} AND operation = {op:String} "
                "AND kind = 'request' AND ts >= {began:DateTime64(3)}",
                parameters={
                    "org": account.org,
                    "ns": account.namespace,
                    "op": _CAPABILITIES,
                    "began": began,
                },
            ).result_rows
            found += [dict(args) for (args,) in rows]
        return found

    deadline = time.monotonic() + 30
    while len(rows := events()) < 2 and time.monotonic() < deadline:
        time.sleep(0.2)
    assert len(rows) >= 2, rows
    for row in rows:
        # Of the answer the row keeps its status and none of the eight words.
        assert row.get("out_status") == "ok", row
        assert not any(word in key for key in row for word in _UNSUPPORTED), row
        assert not {"supported", "unsupported", "unknown"} & set(row.values()), row


def test_capabilities_without_a_declaration_are_denied(linked: Callable[..., _Linked]) -> None:
    """Fails when a call that declares no session protection is answered a word, or when
    an answered call carries the mark of private source text."""
    account = linked(0)
    declared = account.capabilities()
    assert declared["status"] == "ok" and "mirrored" not in declared, declared
    undeclared = account.call(
        account.member, _CAPABILITIES, account.setup["resource"], declared=False
    )
    assert undeclared == {"status": "denied"} | _NO_WORDS


def test_capabilities_of_a_revoked_account_are_denied(linked: Callable[..., _Linked]) -> None:
    """Fails when an account its owner disconnected still answers what its server
    supports."""
    account = linked(2, ("mapped",), once=True)
    if account.live:
        assert account.capabilities("mapped")["status"] == "ok"
        profile = {k: v for k, v in account.setup["mapped"].items() if k != "connection_id"}
        gone = account.call(account.member, "knowledge.source.worker_disconnect", profile)
        assert gone["status"] == "ok", gone
    assert account.capabilities("mapped") == {"status": "denied"} | _NO_WORDS


def test_capabilities_of_a_failing_upstream_are_unavailable_and_a_slow_one_holds_no_postgres_connection(
    linked: Callable[..., _Linked],
) -> None:
    """Fails when a server that answers 503 as a session opens reads as anything but
    `unavailable` with no word, or when a Postgres session of Loom's server stays inside
    a transaction while a capability read waits on a slow one."""
    os.environ.get("LOOM_PG_DSN") or pytest.skip("needs LOOM_PG_DSN (the server's Postgres)")
    account = linked(3, ("resource",))
    with _account_fault(account, "unavailable", "opening"):
        down = account.capabilities()
    assert down == {"status": "unavailable"} | _NO_WORDS
    with _account_fault(account, "slow", "opening"), ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(account.capabilities)
        samples = _sampled_while(lambda: not waiting.done())
        answer = waiting.result()
    assert answer["status"] == "ok", answer
    # Taken while the worker held the request: a held transaction is in each of them.
    late = samples[len(samples) // 2 :]
    assert late and 0 in late, samples


def test_fifty_capability_reads_against_four_slots(linked: Callable[..., _Linked]) -> None:
    """Fifty capability reads of one account at once, each held by a server that is slow
    to open a session. Fails when a call is answered anything but `ok` or `overloaded`,
    when none is refused (the four account slots do not bound them) or none answered,
    when the median call outlasts the operation's budget, when a live read sent while
    they wait is not answered (a capability read took a live read's slot), or when a
    Postgres session stays inside a transaction while they wait. As for the listings,
    the live read needs a fixture prepared with `--concurrent-per-org` above four."""
    os.environ.get("LOOM_PG_DSN") or pytest.skip("needs LOOM_PG_DSN (the server's Postgres)")
    account = linked(3, ("resource",))
    _fifty_against_four_slots(account, account.capabilities, tuple(_UNSUPPORTED), "opening")
