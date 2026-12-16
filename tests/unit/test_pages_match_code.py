"""Pages that list what the code does agree with the code.

The HTTP phase table of the system overview names functions the transport has, in the
order `_make_endpoint` calls them, and both worker READMEs name every route the bundled
proxy forwards. Every case reads source text and pages: none needs a server or a store.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from server.transport import gates, http

ROOT = Path(__file__).resolve().parents[2]
_OVERVIEW = ROOT / "docs" / "architecture" / "system-overview.md"
_HEADING = "### HTTP"
_NAME = re.compile(r"`([^`]+)`")
_PROXY = ROOT / "source_worker" / "proxy.conf"
_READMES = (ROOT / "source_worker" / "chart" / "README.md", ROOT / "source_worker" / "README.md")


def _phases() -> list[tuple[str, list[str]]]:
    """(phase, the names its Code cell backticks) of each row of the table under the
    heading, in table order."""
    lines = _OVERVIEW.read_text().splitlines()
    assert _HEADING in lines, f"{_OVERVIEW.name} has no '{_HEADING}'"
    rows: list[tuple[str, list[str]]] = []
    for line in lines[lines.index(_HEADING) + 1 :]:
        if line.startswith("#"):
            break
        if not line.startswith("|"):
            continue
        phase, code = (cell.strip() for cell in line.strip().strip("|").split("|")[:2])
        if phase == "Phase" or not phase.strip("-"):
            continue
        names = _NAME.findall(code)
        assert names, f"the row '{phase}' names no code"
        rows.append((phase, names))
    assert rows, f"{_OVERVIEW.name} has no phase table under '{_HEADING}'"
    return rows


def _endpoint_calls() -> str:
    """The source of `_make_endpoint` without its comment lines, which name phases in
    prose."""
    source = inspect.getsource(http._make_endpoint)
    return "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))


def test_the_phase_table_names_functions_the_transport_has() -> None:
    """Fails when a row names a function a refactor renamed or removed."""
    for phase, names in _phases():
        for name in names:
            module = gates if name.startswith("gates.") else http
            assert hasattr(module, name.removeprefix("gates.")), (phase, name)


def test_the_phase_table_is_in_call_order() -> None:
    """Each row's first name is a call of `_make_endpoint`, and the rows stand in the
    order of those calls (the first call of a name made twice). Fails when a phase moves
    in the code and not in the table."""
    calls = _endpoint_calls()
    phases = _phases()
    called: dict[str, int] = {}
    for phase, names in phases:
        # A whole name followed by `(`: `_charge` is not `ratelimit.keep_charge(`.
        call = re.search(rf"(?<![\w.]){re.escape(names[0])}\(", calls)
        if call is not None:
            called[phase] = call.start()
    assert list(called) == sorted(called, key=called.__getitem__)
    uncalled = [(phase, names[0]) for phase, names in phases if phase not in called]
    assert not uncalled, uncalled


def _proxy_routes() -> list[str]:
    """The paths the proxy forwards: each exact `location`, and each alternative of the
    request pattern of `location /`."""
    conf = _PROXY.read_text()
    exact = re.findall(r"location = (/v1/\S+) \{", conf)
    pattern = re.search(r'"\^POST /v1/\(([^)]+)\) HTTP', conf)
    assert exact and pattern is not None, f"{_PROXY.name} no longer reads as this test expects"
    return exact + [f"/v1/{name}" for name in pattern.group(1).split("|")]


def test_the_worker_readmes_name_every_route_the_proxy_forwards() -> None:
    """Fails when the proxy forwards a route a README's list leaves out, so a deployment
    qualified from that list never sends it."""
    routes = _proxy_routes()
    for readme in _READMES:
        text = readme.read_text()
        missing = [r for r in routes if not re.search(rf"POST {re.escape(r)}(?![\w/-])", text)]
        assert not missing, (str(readme.relative_to(ROOT)), missing)
