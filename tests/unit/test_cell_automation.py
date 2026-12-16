"""Only a proved public bot pair may reach fenced directory provisioning."""

from __future__ import annotations

import argparse
import contextlib
import copy
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from starlette.testclient import TestClient

from server.cli import cell_bot_proof, cell_control
from server.core.cell_identity import IDENTITY_BYTES
from server.router import app as router_app
from server.router import directory
from server.settings import settings
from tests.unit.test_router_attach import OPERATOR, _cell_row, _Conn, _Store


def pair() -> list[dict[str, str]]:
    return [
        {"purpose": purpose, "name": purpose, "thumbprint": thumbprint * 43}
        for purpose, thumbprint in (("automation", "A"), ("recovery", "B"))
    ]


def test_cell_cli_exposes_explicit_distinct_bot_key_inputs():
    from server.cli.cell import _add_cell_parser

    parser = argparse.ArgumentParser()
    _add_cell_parser(parser.add_subparsers())
    commands = (
        parser._subparsers._group_actions[0].choices["cell"]._subparsers._group_actions[0].choices
    )
    assert "automation" in commands
    args = parser.parse_args(
        [
            "cell",
            "automation",
            "--cell",
            "eu-1",
            "--automation-bot",
            "automation",
            "--automation-thumbprint",
            "A" * 43,
            "--automation-key",
            "/automation",
            "--recovery-bot",
            "recovery",
            "--recovery-thumbprint",
            "B" * 43,
            "--recovery-key",
            "/recovery",
        ]
    )
    assert (args.automation_bot, args.recovery_bot) == ("automation", "recovery")
    assert (args.automation_key, args.recovery_key) == (Path("/automation"), Path("/recovery"))


class BreakGlassConn(_Conn):
    """The fake directory connection with the administration write."""

    async def execute(self, sql: str, *args: Any) -> str:
        if "SET break_glass = $2" in sql:
            self._count()
            self.s.cells[args[0]]["break_glass"] = copy.deepcopy(args[1])
            return "UPDATE 1"
        return await super().execute(sql, *args)


def operator_store(monkeypatch, state: _Store, conn: type[_Conn] = BreakGlassConn) -> _Store:
    """`state` behind the operator credential, through `conn` connections."""
    import hashlib

    monkeypatch.setattr(
        settings, "router_operator_sha256", hashlib.sha256(OPERATOR.encode()).hexdigest()
    )

    @contextlib.asynccontextmanager
    async def connection(**_kwargs):
        yield conn(state)

    monkeypatch.setattr(directory, "_connection", connection)
    return state


@pytest.fixture
def store(monkeypatch):
    return operator_store(
        monkeypatch, _Store(_cell_row(state="serving", mode="enforced", break_glass=[]))
    )


def post(client, state, entries, *, generation=None, token=OPERATOR):
    row = state.cells["eu-1"]
    expected = {name: row[name] for name in directory.CONTROL_FIELDS}
    expected["mutation_generation"] = str(generation or row["mutation_generation"])
    return client.post(
        "/cells/v1/operator/cells/eu-1/administration",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        content=json.dumps({"expected": expected, "bots": entries}, ensure_ascii=True),
    )


def test_metadata_write_records_only_public_pair_and_audits(store):
    before = copy.deepcopy(store.cells["eu-1"])
    client = TestClient(router_app.build_app(router_app.Router()))
    answer = post(client, store, pair())
    assert answer.status_code == 200
    assert answer.json() == {
        "version": 1,
        "cell": "eu-1",
        "deployment_id": "dep-1",
        **{
            entry["purpose"]: {key: entry[key] for key in ("name", "thumbprint")}
            for entry in pair()
        },
    }
    assert store.cells["eu-1"] == {**before, "break_glass": pair()}
    assert store.audit == [("operator", "administration", {"cell": "eu-1", "bots": pair()})]


@pytest.mark.parametrize(
    "fault", ["credential", "generation", "same-key", "secret", "missing", "surrogate"]
)
def test_invalid_provisioning_never_changes_metadata_or_audit(store, fault):
    entries = pair()
    kwargs = {}
    if fault == "credential":
        kwargs["token"] = "wrong"
    elif fault == "generation":
        kwargs["generation"] = UUID(int=99)
    elif fault == "same-key":
        entries[1]["thumbprint"] = entries[0]["thumbprint"]
    elif fault == "secret":
        entries[0]["key_file"] = "/private/key"
    elif fault == "surrogate":
        entries[0]["name"] = "\ud800"
    else:
        entries.pop()
    before = copy.deepcopy(store.cells)
    client = TestClient(router_app.build_app(router_app.Router()))
    answer = post(client, store, entries, **kwargs)
    assert answer.status_code in {401, 400, 409}
    assert store.cells == before and store.audit == []


@pytest.mark.parametrize("size", [IDENTITY_BYTES, IDENTITY_BYTES + 1])
def test_a_bot_name_past_the_identity_bound_is_refused(store, size):
    entries = pair()
    entries[0]["name"] = "a" * size
    client = TestClient(router_app.build_app(router_app.Router()))
    answer = post(client, store, entries)
    if size > IDENTITY_BYTES:
        assert answer.status_code == 400
        assert store.audit == [] and store.cells["eu-1"].get("break_glass") != entries
    else:
        assert answer.status_code == 200
        assert store.cells["eu-1"]["break_glass"] == entries


def _private_key(path: Path) -> str:
    """Write a fresh owner-only P-256 key to `path` and return its thumbprint."""
    import base64
    import hashlib

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from jwt.algorithms import ECAlgorithm

    from server.cli import cell_each_http

    key = ec.generate_private_key(ec.SECP256R1())
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    public = ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    members = {name: public[name] for name in ("crv", "kty", "x", "y")}
    digest = hashlib.sha256(cell_each_http._encoded(members)).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


@pytest.fixture
def keys(tmp_path: Path) -> dict[str, Any]:
    """Arguments naming two real private keys with their thumbprints."""
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    values: dict[str, Any] = {}
    for purpose in ("automation", "recovery"):
        values[f"{purpose}_key"] = directory / purpose
        values[f"{purpose}_thumbprint"] = _private_key(directory / purpose)
    return values


def bot_args(keys: dict[str, Any], **overrides: Any) -> argparse.Namespace:
    values = {
        "cell": "eu-1",
        "automation_bot": "automation",
        "recovery_bot": "recovery",
        "ca_file": None,
        **keys,
    }
    return argparse.Namespace(**{**values, **overrides})


@pytest.mark.asyncio
@pytest.mark.parametrize("proof_fails", [False, True])
async def test_live_pair_proof_precedes_the_only_metadata_mutation(monkeypatch, keys, proof_fails):
    from server.cli import cell_automation

    row = _cell_row(state="serving", mode="enforced")
    row["mutation_generation"] = str(row["mutation_generation"])
    args = bot_args(keys)
    events = []

    async def request(_url, _name, _transport, path, body=None, **kwargs):
        events.append(path or "read")
        if path == "/administration":
            assert body["bots"] == pair()
            assert body["expected"]["mutation_generation"] == str(UUID(int=2))
            return {
                "version": 1,
                "cell": "eu-1",
                "deployment_id": "dep-1",
                **{
                    entry["purpose"]: {key: entry[key] for key in ("name", "thumbprint")}
                    for entry in pair()
                },
            }
        if path == "/claim":
            return {**row, "mutation_generation": str(UUID(int=2))}
        return row

    async def prove(inputs):
        events.append("proof")
        assert isinstance(inputs, cell_bot_proof.Inputs)
        assert (inputs.cell, inputs.deployment_id) == (row["cell"], row["deployment_id"])
        assert inputs.origin == "https://loom.example"
        assert inputs.pems == (
            keys["automation_key"].read_bytes(),
            keys["recovery_key"].read_bytes(),
        )
        if proof_fails:
            raise ValueError("proof refused")
        return pair()

    class Owner:
        conn = object()

        async def call(self, work, *, total_s):
            return await work()

    monkeypatch.setattr(cell_control, "request", request)
    monkeypatch.setattr(cell_control, "paired", AsyncMock())
    monkeypatch.setattr(cell_control, "check_lock", AsyncMock())
    monkeypatch.setattr(cell_bot_proof, "prove_pair", prove)
    work = cell_automation.provision(Owner(), httpx.URL("https://router.example"), args)
    if proof_fails:
        with pytest.raises(ValueError, match="proof refused"):
            await work
        assert events == ["read", "/claim", "proof"]
    else:
        answer = await work
        assert answer["automation"]["name"] == "automation"
        assert events == ["read", "/claim", "proof", "/administration"]


@pytest.mark.asyncio
async def test_configured_authority_mismatch_prevents_claim_and_key_proof(monkeypatch, keys):
    from server.cli import cell_automation

    row = _cell_row(state="serving", mode="enforced")
    row["mutation_generation"] = str(row["mutation_generation"])
    request = AsyncMock(return_value=row)
    proof = AsyncMock(side_effect=AssertionError("proof before authority pairing"))
    monkeypatch.setattr(cell_control, "request", request)
    monkeypatch.setattr(cell_control, "check_lock", AsyncMock())
    monkeypatch.setattr(cell_bot_proof, "prove_pair", proof)

    class Owner:
        class Connection:
            async def fetchval(self, sql):
                assert sql == "SELECT deployment_id FROM loom.authority"
                return "different-deployment"

        conn = Connection()

    with pytest.raises(cell_control.Refused, match="do not match"):
        await cell_automation.provision(
            Owner(), httpx.URL("https://router.example"), bot_args(keys)
        )
    assert request.await_count == 1
    assert request.call_args.kwargs == {"method": "GET"}
    proof.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "error", "match"),
    [
        ("long_name", ValueError, "Bot provisioning proof refused"),
        ("short_thumbprint", ValueError, "Bot provisioning proof refused"),
        ("same_name", ValueError, "Bot provisioning proof refused"),
        ("bad_host", ValueError, "Cell administration refused"),
        ("missing_key_file", FileNotFoundError, None),
        ("other_key", ValueError, "Cell administration refused"),
        ("open_key_permissions", ValueError, "Invalid private cell administration state"),
        ("bad_ca_file", ValueError, "Cell administration refused"),
    ],
)
async def test_bad_bot_arguments_refuse_before_the_claim(monkeypatch, keys, fault, error, match):
    from server.cli import cell_automation

    directory = keys["automation_key"].parent
    overrides: dict[str, Any] = {
        "long_name": {"automation_bot": "a" * (IDENTITY_BYTES + 1)},
        "short_thumbprint": {"recovery_thumbprint": "B" * 42},
        "same_name": {"recovery_bot": "automation"},
        "bad_host": {},
        "missing_key_file": {"recovery_key": directory / "missing"},
        # A real key whose public thumbprint is not the one given.
        "other_key": {"recovery_key": keys["automation_key"]},
        "open_key_permissions": {},
        "bad_ca_file": {"ca_file": directory / "ca.pem"},
    }[fault]
    if fault == "open_key_permissions":
        keys["recovery_key"].chmod(0o644)
    if fault == "bad_ca_file":
        (directory / "ca.pem").write_text("not a certificate\n")
        (directory / "ca.pem").chmod(0o600)
    row = _cell_row(state="serving", mode="enforced")
    row["mutation_generation"] = str(row["mutation_generation"])
    if fault == "bad_host":
        # The coordinator's origin check refuses an underscore in a host label.
        row["host"] = "loom_eu.example"
    request = AsyncMock(return_value=row)
    claim = AsyncMock(side_effect=AssertionError("claimed before the local checks"))
    monkeypatch.setattr(cell_control, "request", request)
    monkeypatch.setattr(cell_control, "claim", claim)

    with pytest.raises(error, match=match):
        await cell_automation.provision(
            object(), httpx.URL("https://router.example"), bot_args(keys, **overrides)
        )
    assert request.await_count == 1
    claim.assert_not_awaited()


def test_bot_proof_accepts_a_whoami_with_fields_it_does_not_prove() -> None:
    import time

    now = int(time.time())
    answer = {
        "authenticated": True,
        "subject": "sa:automation",
        "org": "acme",
        "namespaces": ["*"],
        "roles": ["PLATFORM_ADMIN"],
        "is_service_account": True,
        "kid": "default",
        "exp": now + 50,
        "iat": now - 5,
        "added_later": "ignored",
    }
    assert cell_bot_proof._whoami(answer, "automation") == "acme"
    with pytest.raises(ValueError):
        cell_bot_proof._whoami({k: v for k, v in answer.items() if k != "kid"}, "automation")


@pytest.mark.parametrize(
    ("skew", "lifetime", "accepted"), [(-5, 55, True), (5, 55, True), (0, 120, False)]
)
def test_bot_proof_judges_a_whoami_by_the_tokens_own_lifetime(
    skew: int, lifetime: int, accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    cell_now = int(time.time())
    answer = {
        "authenticated": True,
        "subject": "sa:automation",
        "org": "acme",
        "namespaces": ["*"],
        "roles": ["PLATFORM_ADMIN"],
        "is_service_account": True,
        "kid": "default",
        "exp": cell_now + lifetime,
        "iat": cell_now,
    }
    monkeypatch.setattr(time, "time", lambda: cell_now + skew)
    if accepted:
        assert cell_bot_proof._whoami(answer, "automation") == "acme"
    else:
        with pytest.raises(ValueError):
            cell_bot_proof._whoami(answer, "automation")
