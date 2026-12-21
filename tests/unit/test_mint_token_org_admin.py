"""`loom mint-token --roles org_admin` mints the role only for a subject that already holds a
live org admin row in the token's org, so a deployment with no sign-in can hand an org
admin made with org.admin.add a token that acts as one. A token of `*` administers no org,
and a deployment that keeps no org admin rows has none to mint."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import jwt as pyjwt
import pytest

import server.cli as cli
from server.cli import access
from server.core import org_admins
from server.settings import settings

pytestmark = pytest.mark.usefixtures("stub_model_command")

_MINT = ["mint-token", "--subject", "oz@oth.test", "--namespaces", "*", "--json"]


class _NoKeys:
    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return []


@pytest.fixture(autouse=True)
def _mint_offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[tuple[str, str]]:
    asked: list[tuple[str, str]] = []

    async def is_admin(org: str, subject: str) -> bool:
        asked.append((org, subject))
        return (org, subject) == ("oth", "oz@oth.test")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(settings, "jwt_secret", "a-real-secret-that-is-not-the-default")
    monkeypatch.setattr(
        access, "run_connected", lambda run, **_declared: asyncio.run(run(_NoKeys()))
    )
    monkeypatch.setattr(org_admins, "kept", lambda: True)
    monkeypatch.setattr(org_admins, "is_admin", is_admin)
    return asked


def test_an_org_admin_gets_a_token_that_holds_the_role(
    capsys: pytest.CaptureFixture[str], _mint_offline: list[tuple[str, str]]
) -> None:
    assert cli.main([*_MINT, "--org", "oth", "--roles", "org_admin"]) == 0
    token = json.loads(capsys.readouterr().out)["token"]
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert claims["roles"] == ["org_admin"] and claims["org"] == "oth"
    assert _mint_offline == [("oth", "oz@oth.test")]


@pytest.mark.parametrize(
    ("org", "said"),
    [
        ("acme", "oz@oth.test is not an org admin of acme: make them one first"),
        ("*", "a token of org '*' administers no org: pass --org <the org they administer>"),
    ],
)
def test_anyone_else_gets_no_token(capsys: pytest.CaptureFixture[str], org: str, said: str) -> None:
    assert cli.main([*_MINT, "--org", org, "--roles", "org_admin", "writer"]) == 1
    out, err = capsys.readouterr()
    assert out == "" and said in err


def test_a_deployment_that_keeps_no_org_admins_mints_none(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(org_admins, "kept", lambda: False)
    assert cli.main([*_MINT, "--org", "oth", "--roles", "org_admin"]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "keeps no org admins" in err


def test_the_other_roles_read_no_org_admin_row(
    capsys: pytest.CaptureFixture[str], _mint_offline: list[tuple[str, str]]
) -> None:
    assert cli.main([*_MINT, "--org", "oth", "--roles", "admin"]) == 0
    assert _mint_offline == []
