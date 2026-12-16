"""`loom mint-token --saves-to NAMESPACE` signs where the token's calls that name
no namespace save, under the rules of the two mint routes.

The command passes the value through `asked_saves_to` and `saves_to_target`
(`server/identity/app/token_saves_to.py`) on the claims it is about to sign, so a
namespace the token does not list, only reads or that takes no memory is refused
with the routes' own message and nothing is signed. The one read is the org's
namespace directory, fail-closed. Without the flag the command signs no claim,
reads no directory and imports none of this.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import jwt as pyjwt
import pytest

import server.cli as cli
from server.cli import access
from server.core.errors import BackendUnavailableError
from server.identity.app import namespace_kinds
from server.settings import settings

pytestmark = pytest.mark.usefixtures("stub_model_command")

_MINT = ["mint-token", "--subject", "sa:bot", "--org", "o"]
_LIST = [*_MINT, "--namespaces", "bot,team", "--roles", "writer"]
_REFUSED = "  ✗ --saves-to"


class _NoKeys:
    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return []


class _Directory:
    """`namespace_kinds.kind_map` stood in: the kinds it answers and each read made."""

    def __init__(self, kinds: dict[str, str] | None = None, *, down: bool = False) -> None:
        self.kinds = kinds or {}
        self.down = down
        self.reads: list[tuple[str, bool]] = []

    async def kind_map(self, org: str, *, fail_closed: bool = False) -> dict[str, str]:
        self.reads.append((org, fail_closed))
        if self.down:
            raise BackendUnavailableError("namespace kinds could not be read")
        return dict(self.kinds)


@pytest.fixture(autouse=True)
def _mint_offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A private HOME, a real secret and an empty keyring: the command signs with no
    ClickHouse and stderr carries no dev-secret warning."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(settings, "jwt_secret", "a-real-secret-that-is-not-the-default")
    monkeypatch.setattr(
        access, "run_connected", lambda run, **_declared: asyncio.run(run(_NoKeys()))
    )


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> _Directory:
    """An org whose directory lists `team` as memory and `repo` as a repository."""
    listed = _Directory({"team": "memory", "repo": "code"})
    monkeypatch.setattr(namespace_kinds, "kind_map", listed.kind_map)
    return listed


def _claims(token: str) -> dict[str, Any]:
    return dict(pyjwt.decode(token.strip(), options={"verify_signature": False}))


def _refused(capsys: pytest.CaptureFixture[str], argv: list[str], *, status: int = 2) -> str:
    """The stderr of a mint that is refused: `status`, one `--saves-to` line and
    nothing on stdout, so no token left the command."""
    assert cli.main(argv) == status
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith(_REFUSED) and err.count("\n") == 1, err
    assert "eyJ" not in err
    return err


def test_saves_to_is_signed_into_the_token(
    directory: _Directory, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main([*_LIST, "--saves-to", "team"]) == 0
    out, err = capsys.readouterr()
    claims = _claims(out)
    assert claims["saves_to"] == "team"
    assert claims["namespaces"] == ["bot", "team"] and claims["roles"] == ["writer"]
    assert err == ""
    # One read of the org's directory, and it may not answer on a guess.
    assert directory.reads == [("o", True)]

    assert cli.main([*_LIST, "--ttl-days", "1", "--saves-to", "team", "--json"]) == 0
    out, err = capsys.readouterr()
    summary = json.loads(out)
    assert summary["saves_to"] == "team"
    assert _claims(summary["token"])["saves_to"] == "team"
    assert err == ""


def test_a_namespace_outside_namespaces_is_refused(
    directory: _Directory, capsys: pytest.CaptureFixture[str]
) -> None:
    err = _refused(capsys, [*_LIST, "--saves-to", "elsewhere"])
    assert "saves_to 'elsewhere' must be a memory namespace the token lists and may write" in err
    scoped = [*_MINT, "--namespace-role", "bot=writer", "--saves-to", "team"]
    assert "'team'" in _refused(capsys, scoped)


def test_a_namespace_that_takes_no_memory_is_refused(
    directory: _Directory, capsys: pytest.CaptureFixture[str]
) -> None:
    # A repository, by the directory's kind.
    argv = [*_MINT, "--namespaces", "bot,repo", "--roles", "writer", "--saves-to", "repo"]
    err = _refused(capsys, argv)
    assert "saves_to 'repo' must be a memory namespace the token lists and may write" in err
    # A collection, by its name: the directory lists none.
    argv = [*_MINT, "--namespaces", "bot,col-papers", "--roles", "writer"]
    assert "'col-papers'" in _refused(capsys, [*argv, "--saves-to", "col-papers"])


def test_a_namespace_the_token_only_reads_is_refused(
    directory: _Directory, capsys: pytest.CaptureFixture[str]
) -> None:
    flat = [*_MINT, "--namespaces", "bot,team", "--roles", "viewer", "--saves-to", "team"]
    err = _refused(capsys, flat)
    assert "saves_to 'team' must be a memory namespace the token lists and may write" in err
    scoped = [*_MINT, "--namespace-role", "bot=writer", "--namespace-role", "team=viewer"]
    assert "'team'" in _refused(capsys, [*scoped, "--saves-to", "team"])


def test_saves_to_beside_every_namespace_is_refused(
    directory: _Directory, capsys: pytest.CaptureFixture[str]
) -> None:
    for namespaces in (["*"], ["team", "*"]):
        err = _refused(capsys, [*_MINT, "--namespaces", *namespaces, "--saves-to", "team"])
        assert 'saves_to needs a list without "*": name the namespace before "*"' in err
    assert directory.reads == []  # a `*` names no list to check


def test_saves_to_a_namespace_named_by_namespace_role_is_accepted(
    directory: _Directory, capsys: pytest.CaptureFixture[str]
) -> None:
    scoped = [*_MINT, "--namespace-role", "bot=viewer", "--namespace-role", "team=writer"]
    assert cli.main([*scoped, "--ttl-days", "1", "--saves-to", "team", "--json"]) == 0
    out, err = capsys.readouterr()
    summary = json.loads(out)
    assert summary["saves_to"] == "team" and err == ""
    claims = _claims(summary["token"])
    assert claims["saves_to"] == "team"
    assert claims["ns_roles"] == {"bot": "viewer", "team": "writer"}
    assert claims["namespaces"] == ["bot", "team"]


def test_a_namespace_the_directory_does_not_list_is_accepted(
    directory: _Directory, capsys: pytest.CaptureFixture[str]
) -> None:
    """A token is minted for a namespace its first write registers."""
    argv = [*_MINT, "--namespaces", "bot,fresh", "--roles", "admin", "--ttl-days", "1"]
    assert "fresh" not in directory.kinds
    assert cli.main([*argv, "--saves-to", "fresh"]) == 0
    out, err = capsys.readouterr()
    assert _claims(out)["saves_to"] == "fresh" and err == ""


def test_an_empty_value_and_every_org_are_refused(
    directory: _Directory, capsys: pytest.CaptureFixture[str]
) -> None:
    for empty in ("", "  "):
        err = _refused(capsys, [*_LIST, "--saves-to", empty])
        assert "--saves-to needs a namespace name" in err
    every_org = ["mint-token", "--subject", "sa:bot", "--org", "*"]
    argv = [*every_org, "--namespaces", "bot,team", "--roles", "writer", "--saves-to", "team"]
    err = _refused(capsys, argv)
    assert "--saves-to needs one org: no namespace directory can be read for '*'" in err
    assert directory.reads == []  # nothing is checked against the directory of `*`


def test_no_flag_mints_no_claim_and_reads_no_directory(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def _never(org: str, *, fail_closed: bool = False) -> dict[str, str]:
        raise AssertionError("a mint without --saves-to read the namespace directory")

    monkeypatch.setattr(namespace_kinds, "kind_map", _never)
    # An import of the save-target rules fails while this entry is None.
    monkeypatch.setitem(sys.modules, "server.identity.app.token_saves_to", None)
    scoped = [*_MINT, "--namespace-role", "team=writer", "--ttl-days", "1", "--json"]
    for argv in ([*_LIST, "--ttl-days", "1", "--json"], scoped):
        assert cli.main(argv) == 0
        out, err = capsys.readouterr()
        summary = json.loads(out)
        assert summary["saves_to"] == "" and err == ""
        assert "saves_to" not in _claims(summary["token"])


def test_an_unreadable_directory_refuses_the_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Chaos: the directory read fails. No target is signed on a guess."""
    unreadable = _Directory(down=True)
    monkeypatch.setattr(namespace_kinds, "kind_map", unreadable.kind_map)
    err = _refused(capsys, [*_LIST, "--saves-to", "team"], status=1)
    assert "the namespace directory could not be read; no token" in err
    assert unreadable.reads == [("o", True)]
