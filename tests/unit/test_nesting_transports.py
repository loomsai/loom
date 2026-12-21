"""The app a case imports after the transport stand-ins replaced the op list serves the
registry's ops: `tests/unit/nesting_transports.py` and `tests/unit/mcp_probe.py` import
it when they are imported, which is before either replaces the list."""

from __future__ import annotations

import pytest

from tests.unit.conftest import _REPO

pytest_plugins = ["pytester"]

# How each helper replaces the op list.
_WIRE = """
from pydantic import BaseModel

from tests.unit.nesting_transports import probe, wire


class _In(BaseModel):
    pass


class _Out(BaseModel):
    pass


async def _run(_inp):
    return _Out()


def _replace(monkeypatch):
    wire(monkeypatch, [probe("test.wired", _In, _Out, _run, writes=False)])
"""
_SERVE_PROBE = """
from tests.unit.mcp_probe import serve_probe as _replace
"""
# The first case imports `server.main` while the op list is the helper's; the second
# reads the app the process keeps.
_INNER_CASES = """

def test_a_case_imports_the_app_after_the_stand_ins_replaced_the_op_list(monkeypatch):
    _replace(monkeypatch)
    from server import main  # noqa: F401


def test_the_app_serves_the_registrys_ops():
    from server import main

    assert main.app.url_path_for("memory.search") == "/v1/memory.search"
"""
# A hang at the inner import fails the case at this bound, not the job that runs it.
_INNER_TIMEOUT_S = 600


@pytest.mark.parametrize(
    "replace", [pytest.param(_WIRE, id="wire"), pytest.param(_SERVE_PROBE, id="serve_probe")]
)
def test_the_app_imported_after_the_stand_ins_serves_the_registrys_ops(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, replace: str
) -> None:
    """Fails when the helper no longer imports the app: the app is then built from the
    probe ops of the first case that imports it, and every later case of the process
    that posts a registry op to it gets a 404."""
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makepyfile(test_inner=replace + _INNER_CASES)
    result = pytester.runpytest_subprocess(
        "-p", "no:randomly", "-p", "no:cacheprovider", timeout=_INNER_TIMEOUT_S
    )
    result.assert_outcomes(passed=2)
