"""`loom mint-token --namespaces`: a comma-joined list must not mint one bogus
namespace named "a,b" (a token that 403s everywhere and reads as broken
membership to the caller), and `-`, which names no namespace, is signed neither
as an entry of `--namespaces` nor as the namespace of a `--namespace-role`."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import jwt as pyjwt
import pytest

import server.cli as cli
from server.cli import access
from server.cli.access import _invalid_namespace_names, _normalize_namespace_args
from server.core.naming import NO_NAMESPACE_NAMED
from server.settings import settings

_MINT = ["mint-token", "--subject", "sa:bot", "--org", "o"]


class _NoKeys:
    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return []


@pytest.fixture
def mint_offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stub_model_command: None) -> None:
    """A private HOME, a real secret and an empty keyring: the command signs with no
    ClickHouse and stderr carries no dev-secret warning."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(settings, "jwt_secret", "a-real-secret-that-is-not-the-default")
    monkeypatch.setattr(
        access, "run_connected", lambda run, **_declared: asyncio.run(run(_NoKeys()))
    )


def _claims(token: str) -> dict[str, Any]:
    return dict(pyjwt.decode(token.strip(), options={"verify_signature": False}))


def test_comma_and_space_separated_lists_are_the_same():
    assert _normalize_namespace_args(["a,b", "c"]) == ["a", "b", "c"]
    assert _normalize_namespace_args(["a", "b", "c"]) == ["a", "b", "c"]
    assert _normalize_namespace_args(["a, b ,,c,"]) == ["a", "b", "c"]
    assert _normalize_namespace_args(["*"]) == ["*"]
    assert _normalize_namespace_args(None) == []


def test_order_kept_and_deduped():
    assert _normalize_namespace_args(["b,a", "b", "a"]) == ["b", "a"]


def test_names_with_whitespace_are_rejected():
    assert _invalid_namespace_names(["ok-name", "bad name", "tab\tname"]) == [
        "bad name",
        "tab\tname",
    ]
    assert _invalid_namespace_names(["idfull-off", "support-bot"]) == []


@pytest.mark.parametrize(
    "named",
    [["--namespaces", "-"], ["--namespaces", "team", "-"], ["--namespace-role=-=writer"]],
    ids=["only", "beside-a-name", "namespace-role"],
)
def test_the_mint_signs_no_namespace_named_with_the_sentinel(
    mint_offline: None, capsys: pytest.CaptureFixture[str], named: list[str]
) -> None:
    """Fails when `loom mint-token` signs a token whose `namespaces` or `ns_roles` hold
    `-`, or repeats the entry in its refusal: exit 2, one line, no token."""
    assert cli.main([*_MINT, *named]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == f"  ✗ {NO_NAMESPACE_NAMED}\n"


def test_the_mint_splits_trims_and_drops_empty_pieces(
    mint_offline: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command refuses an empty piece of `--namespaces`, signs one, or
    signs white space around a namespace or around the role of a `--namespace-role`."""
    assert cli.main([*_MINT, "--namespaces", "team,,", " "]) == 0
    out, err = capsys.readouterr()
    assert _claims(out)["namespaces"] == ["team"] and err == ""
    assert cli.main([*_MINT, "--namespace-role", "team= writer "]) == 0
    out, err = capsys.readouterr()
    assert _claims(out)["ns_roles"] == {"team": "writer"} and err == ""
