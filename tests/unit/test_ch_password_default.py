"""The test suites default the ClickHouse password to the server's own default.

A store opened from the environment with no LOOM_CH_PASSWORD set must log in as the
server would. `ch_target` in tests/integration/_resources.py reads the default of
`ch_password` in server/settings/catalog.py, the source of truth. tests/conftest.py
reads the variable with a literal fallback, and a fallback that differs from the
server's fails setup with AUTHENTICATION_FAILED.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from server.settings.catalog import ClickHouseSettings
from tests.integration import _resources

CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"
SERVER_DEFAULT = ClickHouseSettings.model_fields["ch_password"].default


def test_the_integration_store_defaults_the_password_to_the_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOM_CH_HOST", "ch.invalid")
    monkeypatch.delenv("LOOM_CH_PASSWORD", raising=False)
    assert _resources.ch_target()["password"] == SERVER_DEFAULT


def test_the_integration_store_takes_a_password_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOM_CH_HOST", "ch.invalid")
    monkeypatch.setenv("LOOM_CH_PASSWORD", "")
    assert _resources.ch_target()["password"] == ""


def _fallbacks(path: Path) -> list[object]:
    """The second argument of every `os.environ.get("LOOM_CH_PASSWORD", <literal>)`."""
    out: list[object] = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "LOOM_CH_PASSWORD"
        ):
            fallback = node.args[1] if len(node.args) > 1 else None
            out.append(fallback.value if isinstance(fallback, ast.Constant) else None)
    return out


def test_the_conftest_fallback_is_the_servers_default() -> None:
    found = _fallbacks(CONFTEST)
    assert found, "tests/conftest.py no longer reads LOOM_CH_PASSWORD with a fallback"
    assert found == [SERVER_DEFAULT] * len(found)
