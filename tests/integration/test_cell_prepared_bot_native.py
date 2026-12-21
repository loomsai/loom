"""A prepared later cell provisions both key-proof bots through its public router, and stays
`attaching`. Needs LOOM_PG_DSN (a primary with a synchronous standby) and LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from server.cli.cell_attach_beats import widened_window_s
from server.core import provider_process
from server.insights.store import provider_participants
from server.observability import audit
from server.settings import settings
from tests.integration._cell_each_fleet import (
    _cell_env,
    _keys,
    _provision,
    child,
    private_file,
    tls_pair,
)
from tests.integration._eventually import wait_until
from tests.integration._pg_database import create_database, drop_database
from tests.integration._ports import free_port
from tests.integration._resources import ch_client_from_env, ch_target, unique_org
from tests.integration._spawn import ROOT, loom_server


def _observe_births(monkeypatch, prefix):
    """Observe real Popen objects; their existing supervisors still own all cleanup."""
    original = subprocess.Popen
    births = []

    def observe(*args, **kwargs):
        process = original(*args, **kwargs)
        env = kwargs.get("env") or {}
        if not env.get("LOOM_INSTANCE_LABEL", "").startswith(prefix):
            return process
        item = {"process": process, "node": env["LOOM_INSTANCE_LABEL"], "error": None}
        births.append(item)
        try:
            proof = provider_process.host_proof().split("|")
            proof[4:6] = [str(process.pid), provider_process._start_ticks(process.pid)]
            item["proof"] = provider_process.certified("|".join(proof))
            assert os.stat(f"/proc/{process.pid}").st_uid == os.geteuid()
            stat = Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()
            assert int(stat[1]) == os.getpid()
            argv = list(args[0])
            command = argv[argv.index("-m") + 1 :]
            item["participant"] = command[:2] == ["uvicorn", "server.main:app"] or (
                command[:2] == ["server.cli", "bot"]
                or command[:3]
                in (["server.cli", "cell", "prepare"], ["server.cli", "cell", "attach"])
            )
        except BaseException as error:  # noqa: BLE001 — the real supervisor must receive its child and reap it.
            item["error"] = type(error).__name__
        return process

    monkeypatch.setattr(subprocess, "Popen", observe)
    return births


def _cleanup(errors, action, *args, **kwargs):
    try:
        action(*args, **kwargs)
    except BaseException as error:  # noqa: BLE001 — every owned cleanup runs before the first failure is raised.
        errors.append(error)


@contextmanager
def _report_cleanup_errors(errors):
    """Raise the first failure, the stack's own or a cleanup's, noting the others by type."""
    try:
        yield
    finally:
        original = sys.exception()
        selected = original if original is not None else next(iter(errors), None)
        for error in errors:
            if selected is not None and error is not selected:
                selected.add_note(f"owned cleanup also failed: {type(error).__name__}")
        if original is None and selected is not None:
            raise selected


def _enter(stack, errors, context):
    value = context.__enter__()
    stack.callback(_cleanup, errors, context.__exit__, None, None, None)
    return value


def _drop(cleanup, kind, name, action, *args):
    births = cleanup["births"]
    attempted = False
    try:
        # A live child could still write: its stores stay.
        assert all(item["process"].poll() is not None for item in births), (
            "Owned runtime remains: its stores must be retained"
        )
        attempted = True
        action(*args)
    except BaseException as error:  # Retain exact owned resource identifiers and the first failure.
        try:
            cleanup["retained"].append(
                {"kind": kind, "database": name, "deletion_attempted": attempted}
            )
            encoded = (
                json.dumps(
                    {
                        "schema": "loom.native-prepared-bot-proof.incomplete.v1",
                        "retained_or_unconfirmed_stores": cleanup["retained"],
                    },
                    indent=2,
                )
                + "\n"
            )
            print(encoded)
            if evidence := os.environ.get("NATIVE_PREPARED_BOT_PROOF"):
                Path(evidence).write_text(encoded)
        except BaseException as reporting:  # noqa: BLE001 — failed retention evidence must preserve the actual cleanup refusal.
            error.add_note(f"retention evidence also failed: {type(reporting).__name__}")
        raise


def _drop_clickhouse(name):
    client = ch_client_from_env(database="")
    try:
        client.command(f"DROP DATABASE `{name}` SYNC")
    finally:
        first = sys.exception()
        try:
            client.close()
        except BaseException as error:  # Preserve a failed database deletion.
            if first is None:
                raise
            first.add_note(f"cleanup client close also failed: {type(error).__name__}")


def _operator(node, router, operator):
    return {
        **node["env"],
        "LOOM_CELL_ROUTER_URL": router,
        "LOOM_ROUTER_OPERATOR_TOKEN": operator,
        "LOOM_CELL_ROUTER_TOKEN": "",
    }


def _prepare(node, router, operator, *, later):
    command = [
        "server.cli",
        "cell",
        "prepare",
        "--cell",
        node["cell"],
        "--host",
        node["origin"].removeprefix("https://"),
        "--credential-sha256",
        hashlib.sha256(node["credential"].encode()).hexdigest(),
        "--router",
        router,
        "--wait",
        "120",
    ]
    if later:
        command += ["--probe-url", node["probe"], "--upstream-url", node["upstream"]]
    end = time.monotonic() + 120
    answer = json.loads(child(command, _operator(node, router, operator)).stdout)
    assert answer["is_first"] is (not later)
    assert answer["mode"] == ("enforced" if later else "recording")
    return end


def _ready(node, certificate, end):
    context = ssl.create_default_context(cafile=str(certificate))
    with httpx.Client(verify=context, follow_redirects=False, trust_env=False, timeout=5) as client:

        def ready():
            response = client.get(node["origin"] + "/v1/health")
            if response.status_code != 200:
                return False
            body = response.json()
            return body.get("readiness", {}).get("ready") is True

        remaining = end - time.monotonic()
        assert remaining > 0, "The original preparation budget expired"
        wait_until(
            ready, max_wait=remaining, interval=0.2, description="prepared own-host readiness"
        )
        response = client.get(node["origin"] + "/v1/health/deployment")
        assert response.status_code == 200
        assert response.json()["deployment_id"] == node["deployment_id"]


def _retired(births, nodes):
    participant_ids = []
    expected = {label: set() for label in nodes}
    for item in births:
        assert item["error"] is None, "An actual child birth could not be certified"
        process = item["process"]
        assert process.returncode is not None
        assert provider_process.proves_stopped(item["proof"])
        if not item["participant"]:
            continue
        node = nodes[item["node"]]
        expected[item["node"]].add(item["proof"])
        rows = (
            node["ch"]
            .query(
                "SELECT participant_id, state, stale_after_s, transition_id, version "
                "FROM {db:Identifier}._provider_participants FINAL WHERE host_proof={proof:String}",
                parameters={"db": node["database"], "proof": item["proof"]},
            )
            .result_rows
        )
        assert len(rows) == 1
        identity, state, stale, transition, version = rows[0]
        assert state == "retired" and stale == 0 and str(transition) == str(UUID(int=0))
        assert version > 0 and provider_process.has_certificate(item["proof"])
        running = node["ch"].query(
            provider_participants.RUNNING_LOCAL_SQL,
            parameters={"tag": provider_process.participant_tag(identity)},
        )
        assert running.result_rows == [(0,)]
        participant_ids.append(str(identity))
    assert len(participant_ids) == len(set(participant_ids))
    for label, node in nodes.items():
        rows = (
            node["ch"]
            .query(
                "SELECT host_proof FROM {db:Identifier}._provider_participants FINAL LIMIT 65",
                parameters={"db": node["database"]},
            )
            .result_rows
        )
        assert len(rows) <= 64 and {row[0] for row in rows} == expected[label]
    return participant_ids


async def _pg_token_rows(dsn):
    """The bots, OAuth state rows and assertion replay marks the Postgres authority keeps."""
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        bots = await conn.fetchval("SELECT count(*) FROM loom.machine_identities")
        states = await conn.fetchval("SELECT count(*) FROM loom.oauth_state")
        marks = await conn.fetch(
            "SELECT claim_key, value, expires_at FROM loom.oauth_signin_state LIMIT 3"
        )
        return bots, states, [tuple(mark) for mark in marks]
    finally:
        await conn.close()


def _token_writes(node):
    params = {"db": node["database"]}
    ch = node["ch"]
    bots, states, marks = asyncio.run(_pg_token_rows(node["env"]["LOOM_PG_DSN"]))
    assert bots == 2
    assert states == 0
    assert len(marks) == 2
    for key, value, expires in marks:
        assert re.fullmatch(r"assertion:[0-9a-f]{64}", key)
        assert re.fullmatch(r"used:[0-9a-f]{16}", value) and expires.timestamp() > 0
    result = ch.query(
        "SELECT ts, event_type, org, namespace, actor, subject, request_id, row_hash, token_id "
        "FROM {db:Identifier}.audit_log ORDER BY ts LIMIT 5",
        parameters=params,
    )
    rows = [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]
    assert len(rows) == 4
    assert {row["event_type"] for row in rows} == {"auth.machine_created", "auth.machine_token"}
    tokens = [row for row in rows if row["event_type"] == "auth.machine_token"]
    assert len(tokens) == 2 and {row["actor"] for row in tokens} == {
        "sa:" + node[p]["name"] for p in ("automation", "recovery")
    }
    for row in rows:
        assert row["org"] == node["org"] and row["namespace"] == "-"
        assert audit.row_matches_hash(row)
    for row in tokens:
        subject = json.loads(row["subject"])
        assert subject.keys() == {"jti", "by", "ttl_s", "platform_admin"}
        assert subject["by"] == "key" and subject["ttl_s"] == 60
        assert subject["platform_admin"] is True and subject["jti"]
    return {"machine_rows": 2, "assertion_replay_marks": 2, "token_audits": 2}


def _operator_row(case):
    """The later cell's row as the operator API serves it."""
    with httpx.Client(
        verify=ssl.create_default_context(cafile=str(case.certificate[0])),
        trust_env=False,
        follow_redirects=False,
        timeout=15,
    ) as client:
        response = client.get(
            case.router + "/cells/v1/operator/cells/later",
            headers={"Authorization": "Bearer " + case.operator},
        )
    assert response.status_code == 200
    return response.json()


def _directory_after_provision(case, later, registered, after):
    """The stored row after provisioning: still prepared, only the public pair written."""
    import asyncpg

    assert (after["state"], after["mode"], after["placed_orgs"]) == ("attaching", "enforced", 0)
    assert (after["current_fp"], after["next_fp"]) == (
        registered["current_fp"],
        registered["next_fp"],
    )
    assert after["mutation_generation"] != registered["mutation_generation"]
    pair = sorted(
        (
            {"purpose": p, "name": later[p]["name"], "thumbprint": later[p]["thumbprint"]}
            for p in ("automation", "recovery")
        ),
        key=lambda entry: entry["purpose"],
    )

    async def read():
        conn = await asyncpg.connect(case.router_dsn)
        try:
            stored = await conn.fetchval(
                "SELECT break_glass FROM loom_router.cells WHERE cell = 'later'"
            )
            audits = await conn.fetch(
                "SELECT detail FROM loom_router.audit WHERE action = 'administration' "
                "AND detail->>'cell' = 'later' LIMIT 2"
            )
            return stored, audits
        finally:
            await conn.close()

    stored, audits = asyncio.run(read())
    stored = json.loads(stored)
    assert sorted(stored, key=lambda entry: entry["purpose"]) == pair  # no key material
    assert len(audits) == 1
    detail = json.loads(audits[0]["detail"])
    assert sorted(detail["bots"], key=lambda entry: entry["purpose"]) == pair
    return {"state": after["state"], "mode": after["mode"], "placed_orgs": 0, "pair": pair}


async def _local_prepared(dsn):
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        first = await conn.fetchrow("SELECT is_first, cell FROM loom.cell_first")
        assert dict(first) == {"is_first": False, "cell": "later"}
        assert await conn.fetchval("SELECT mode FROM loom.tenancy_mode") == "enforced"
        assert await conn.fetchval("SELECT count(*) FROM loom.tenancy") == 0
        own = await conn.fetchrow("SELECT current_fp, next_fp FROM loom.cell_self")
        return {
            name: json.loads(value) if value is not None else None for name, value in own.items()
        }
    finally:
        await conn.close()


async def _no_backends(admin_dsn, databases):
    import asyncpg

    conn = await asyncpg.connect(admin_dsn)
    try:
        return (
            await conn.fetchval(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = ANY($1::text[]) "
                "AND backend_type = 'client backend'",
                databases,
            )
            == 0
        )
    finally:
        await conn.close()


@dataclass
class _NativeCase:
    resources: ExitStack
    stores: ExitStack
    cleanup: dict
    cleanup_errors: list
    admin: Any
    admin_dsn: str
    home: Path
    router: str
    router_dsn: str
    router_name: str
    certificate: tuple[Path, Path]
    prefix: str
    nodes: dict
    operator: str


def _fresh_node(case, name, public_port):
    pg_name, dsn = asyncio.run(create_database(case.admin_dsn))
    case.stores.callback(
        _cleanup,
        case.cleanup_errors,
        _drop,
        case.cleanup,
        "postgres",
        pg_name,
        lambda n=pg_name: asyncio.run(drop_database(case.admin_dsn, n, force=False)),
    )
    database = "native_bots_" + uuid4().hex
    for db in (database, database + "_telemetry"):
        case.admin.command(f"CREATE DATABASE `{db}`")
        case.stores.callback(
            _cleanup,
            case.cleanup_errors,
            _drop,
            case.cleanup,
            "clickhouse",
            db,
            _drop_clickhouse,
            db,
        )
    env = _cell_env(name, dsn, database, case.router, case.certificate[0])
    api_port = free_port()
    origin = f"https://127.0.0.1:{public_port}"
    env.update(
        {
            "LOOM_PUBLIC_BASE_URL": origin,
            "LOOM_OAUTH_ISSUER": origin,
            "LOOM_JWT_ISSUER": origin,
            "LOOM_INSTANCE_LABEL": case.prefix + ":" + name,
            "LOOM_INSTANCE_HEARTBEAT_SECONDS": "1",
            "LOOM_PG_DURABILITY": "synchronous",
            "LOOM_EMBEDDING_PROVIDER": "fake",
            "LOOM_LLM_MODEL": "fake-echo-1",
            "LOOM_REQUIRE_REAL_PROVIDERS": "false",
            "LOOM_SHUTDOWN_READY_DELAY_S": "0",
        }
    )
    credential = env["LOOM_CELL_ROUTER_TOKEN"]
    node = {
        "cell": name,
        "env": env,
        "origin": origin,
        "database": database,
        "credential": credential,
        "upstream": f"http://127.0.0.1:{api_port}",
        "probe": "http://127.0.0.1:" + env["LOOM_CELL_PROBE_PORT"],
        "api_port": api_port,
        "pg_name": pg_name,
        "org": unique_org("native-bots-" + name),
    }
    bootstrap_env = {**env, "LOOM_CELL": "", "LOOM_CELL_ROUTER_TOKEN": ""}
    child(["server.cli", "migrate"], bootstrap_env)
    # The ordinary paired authority initializer, before either bot or target web boot.
    authority = child(["tests.integration._prepared_authority"], bootstrap_env)
    node["deployment_id"] = authority.stdout.strip().splitlines()[-1]
    for purpose in ("automation", "recovery"):
        bot_name = purpose + "-" + uuid4().hex[:12]
        key_file = case.home / (bot_name + ".pem")
        public_file = case.home / (bot_name + ".pub.pem")
        for path in (key_file, public_file):
            case.resources.callback(_cleanup, case.cleanup_errors, path.unlink, missing_ok=True)
        bot = node[purpose] = _keys(case.home, bot_name)
        private_file(public_file, bot["public_key"])
        child(
            [
                "server.cli",
                "bot",
                "create",
                "--name",
                bot["name"],
                "--org",
                node["org"],
                "--platform-admin",
                "--public-key",
                str(public_file),
            ],
            bootstrap_env,
        )
    node["ch"] = ch_client_from_env(database=database)
    case.resources.callback(_cleanup, case.cleanup_errors, node["ch"].close)
    return node


def _prove_normal_cycle(case):
    first, later = list(case.nodes.values())
    router_env = {
        **first["env"],
        "LOOM_CELL": "",
        "LOOM_PG_DSN": "",
        "LOOM_ROUTER_PG_DSN": case.router_dsn,
        "LOOM_CELL_ROUTER_TOKEN": "",
        "LOOM_ROUTER_OPERATOR_SHA256": hashlib.sha256(case.operator.encode()).hexdigest(),
        "LOOM_ROUTER_SHARED_HOST": first["origin"].removeprefix("https://"),
        "LOOM_ROUTER_UPSTREAM_URL": first["upstream"],
        "LOOM_ROUTER_UPSTREAM_PROBE_URL": first["probe"],
        "LOOM_INSTANCE_LABEL": case.prefix + ":router",
    }
    child(["server.cli", "router", "migrate"], router_env)

    with ExitStack() as services:
        _enter(
            services,
            case.cleanup_errors,
            loom_server(
                "native-first-router",
                router_env,
                port=httpx.URL(first["origin"]).port,
                tls_files=case.certificate,
                router=True,
            ),
        )
        # Only the existing FIRST deployment follows its supported CELL-unset rollout.
        with ExitStack() as initial:
            _enter(
                initial,
                case.cleanup_errors,
                loom_server(
                    "native-first-open",
                    {**first["env"], "LOOM_CELL": ""},
                    port=first["api_port"],
                ),
            )
            _prepare(first, case.router, case.operator, later=False)
        if case.cleanup_errors:
            raise case.cleanup_errors[0]
        _enter(
            services,
            case.cleanup_errors,
            loom_server(
                "native-first-cell",
                first["env"],
                port=first["api_port"],
            ),
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(settings, "instance_heartbeat_seconds", 1.0)
            window = widened_window_s()
        # Stopped unset writers must age past the normal first-attach source bound.
        time.sleep(window)
        child(
            [
                "server.cli",
                "cell",
                "attach",
                "--cell",
                first["cell"],
                "--router",
                case.router,
                "--ch-allow-user",
                ch_target()["username"],
            ],
            _operator(first, case.router, case.operator),
        )
        _ready(first, case.certificate[0], time.monotonic() + 45)
        _provision(
            {**first, "env": _operator(first, case.router, case.operator)},
            case.router,
            case.operator,
            case.certificate[0],
        )
        _enter(
            services,
            case.cleanup_errors,
            loom_server(
                "native-later-router",
                router_env,
                port=httpx.URL(later["origin"]).port,
                tls_files=case.certificate,
                router=True,
            ),
        )
        _enter(
            services,
            case.cleanup_errors,
            loom_server(
                "native-later-cell",
                later["env"],
                port=later["api_port"],
            ),
        )
        with httpx.Client(timeout=5, trust_env=False) as client:
            gated = client.get(later["upstream"] + "/v1/health").json()
        assert gated["readiness"]["checks"]["cell"]["ok"] is False
        end = _prepare(later, case.router, case.operator, later=True)
        _ready(later, case.certificate[0], end)
        own = asyncio.run(_local_prepared(later["env"]["LOOM_PG_DSN"]))
        registered = _operator_row(case)
        assert registered["state"] == "attaching" and registered["mode"] == "enforced"
        assert registered["upstream_url"] == later["upstream"]
        assert (registered["current_fp"], registered["next_fp"]) == (
            own["current_fp"],
            own["next_fp"],
        )
        # Normal provisioning proves both keys through OAuth, whoami and cell.bot_identity.
        _provision(
            {**later, "env": _operator(later, case.router, case.operator)},
            case.router,
            case.operator,
            case.certificate[0],
        )
        assert asyncio.run(_local_prepared(later["env"]["LOOM_PG_DSN"])) == own
        directory = _directory_after_provision(case, later, registered, _operator_row(case))
        token_writes = _token_writes(later)
        receipt = {
            "schema": "loom.native-prepared-bot-proof.v1",
            "token_writes": token_writes,
            "first_cell": first["cell"],
            "later_cell": later["cell"],
            "later_deployment_id": later["deployment_id"],
            "directory": directory,
            "bots": {
                p: {k: later[p][k] for k in ("name", "thumbprint")}
                for p in ("automation", "recovery")
            },
        }
    if case.cleanup_errors:
        raise case.cleanup_errors[0]
    receipt["retired_participant_ids"] = _retired(case.cleanup["births"], case.nodes)
    wait_until(
        lambda: asyncio.run(
            _no_backends(
                case.admin_dsn,
                [case.router_name, *(node["pg_name"] for node in case.nodes.values())],
            )
        ),
        max_wait=5,
        interval=0.1,
        description="owned native backends closed",
    )
    return receipt


@pytest.fixture
def native_environment(monkeypatch):
    admin_dsn = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    ch_target()
    native_ch_env = {key: value for key, value in os.environ.items() if key.startswith("LOOM_CH_")}
    for key in list(os.environ):
        if key.startswith("LOOM_"):
            monkeypatch.delenv(key)
    for key, value in native_ch_env.items():
        monkeypatch.setenv(key, value)
    return admin_dsn


def test_normal_prepared_later_cell_proves_both_bootstrap_keys(
    native_environment, monkeypatch, tmp_path
):
    admin_dsn = native_environment
    head, tree = subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD", "HEAD^{tree}"], text=True
    ).split()
    prefix = "ci:prepared-bots:" + uuid4().hex
    home = tmp_path / "prepared-bots"
    home.mkdir(mode=0o700)
    births = _observe_births(monkeypatch, prefix)
    cleanup_errors = []
    cleanup = {"births": births, "retained": []}
    with _report_cleanup_errors(cleanup_errors), ExitStack() as stores:
        with ExitStack() as resources:
            for path in (home / "native.crt", home / "native.pem"):
                resources.callback(_cleanup, cleanup_errors, path.unlink, missing_ok=True)
            certificate = tls_pair(home, "native")
            operator = "lco_" + secrets.token_hex(64)
            router_name, router_dsn = asyncio.run(create_database(admin_dsn))
            stores.callback(
                _cleanup,
                cleanup_errors,
                _drop,
                cleanup,
                "postgres",
                router_name,
                lambda: asyncio.run(drop_database(admin_dsn, router_name, force=False)),
            )
            admin = ch_client_from_env(database="")
            resources.callback(_cleanup, cleanup_errors, admin.close)
            first_public, later_public = free_port(), free_port()
            router = f"https://127.0.0.1:{first_public}"

            case = _NativeCase(
                resources=resources,
                stores=stores,
                cleanup=cleanup,
                cleanup_errors=cleanup_errors,
                admin=admin,
                admin_dsn=admin_dsn,
                home=home,
                router=router,
                router_dsn=router_dsn,
                router_name=router_name,
                certificate=certificate,
                prefix=prefix,
                nodes={},
                operator=operator,
            )
            for name, public_port in (("first", first_public), ("later", later_public)):
                node = _fresh_node(case, name, public_port)
                case.nodes[node["env"]["LOOM_INSTANCE_LABEL"]] = node
            receipt = _prove_normal_cycle(case)
            receipt.update(head=head, tree=tree)
        if cleanup_errors:
            raise cleanup_errors[0]
        if evidence := os.environ.get("NATIVE_PREPARED_BOT_PROOF"):
            Path(evidence).write_text(json.dumps(receipt, indent=2) + "\n")
