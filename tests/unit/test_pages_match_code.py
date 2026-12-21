"""Pages that list what the code does agree with the code.

The HTTP phase table of the system overview names functions the transport has, in the
order `_make_endpoint` calls them, both worker READMEs name every route the bundled
proxy forwards, and the backup page's check of a fold reads every retention stamp column
and its step 6 for replicated tables allows for the replicas' clock difference. Every case
reads source text and pages: none needs a server or a store.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from server.core.retention_stamps import STAMP_COLUMNS
from server.storage.retention_state import CLOCK_MARGIN_S
from server.transport import gates, http
from tests.integration._documented_sql import statements

ROOT = Path(__file__).resolve().parents[2]
_OVERVIEW = ROOT / "docs" / "architecture" / "system-overview.md"
_HEADING = "### HTTP"
_NAME = re.compile(r"`([^`]+)`")
_PROXY = ROOT / "source_worker" / "proxy.conf"
_READMES = (ROOT / "source_worker" / "chart" / "README.md", ROOT / "source_worker" / "README.md")
_BACKUP = ROOT / "docs" / "operations" / "backup-and-recovery.md"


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


def test_the_backup_fold_check_reads_every_stamp_column() -> None:
    """Fails when a stamp column is added and step 4 of the backup page's "Patch parts and
    a native backup" leaves it out of its checksum, so a patch that changed only that
    column passes the check unfolded."""
    assert f"cityHash64({', '.join(STAMP_COLUMNS)})" in _BACKUP.read_text()


def test_the_backup_step_six_on_replicas_reads_every_replica_past_the_clock_margin() -> None:
    """The backup page's step 6 for replicated tables is step 6 read from every replica,
    from step 1's time less the clock difference between replicas the retention workers
    allow for."""
    *_, written, on_cluster = statements(
        "operations/backup-and-recovery.md", "Patch parts and a native backup", level=3
    )
    assert on_cluster == written.replace(
        "system.part_log", "clusterAllReplicas('loom', system.part_log)"
    ).replace(
        "'<the time from step 1>'",
        f"toDateTime('<the time from step 1>') - INTERVAL {CLOCK_MARGIN_S} SECOND",
    )
