"""The requests a quiet turn sends, by kind of source, and the sources one pass polls at
the defaults: the stated numbers (tests/unit/source_quiet_turns.py) follow the defaults,
every kind has the case that counts its requests, and the page states the same numbers."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import get_args

from server.knowledge.domain import sources as domain_sources
from server.knowledge.domain.mcp_worker_source import WorkerMode
from server.settings import Settings
from tests.unit.source_quiet_turns import (
    ASSIGNED_LOOM_OPS,
    ASSIGNED_TURNS_A_RUN,
    ASSIGNED_UPSTREAM_CALLS,
    KINDS,
    quota_of,
    sources_a_pass_polls,
)

_REPO = Path(__file__).resolve().parents[2]
_PAGE = _REPO / "docs" / "architecture" / "document-sources.md"
_HEADING = "What a quiet turn asks of the upstream"
_CASE = "test_a_quiet_turn_sends_the_stated_number_of_requests"
# The file beside whose fixture each kind's case lives.
_CASE_FILES = {
    "gdrive": "test_knowledge_source_sync.py",
    "notion": "test_notion_source_sync.py",
    "linear": "test_knowledge_source_sync_linear.py",
    "recording": "test_knowledge_source_recordings.py",
    "slack": "test_knowledge_source_slack.py",
    "crawl": "test_crawl_composed_flow.py",
    "snapshot": "test_worker_source_copies.py",
    "selected_refresh": "test_worker_source_copies.py",
}
# The sources one claim of a worker subject reads.
_CLAIM_READS = int(Settings.model_fields["knowledge_sources_max_per_namespace"].default)


def _rows() -> dict[str, list[str]]:
    """The table under the heading, by the name in backticks its first cell starts with."""
    section = _PAGE.read_text().split(f"### {_HEADING}\n", 1)[1].split("\n#", 1)[0]
    rows: dict[str, list[str]] = {}
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if line.startswith("|") and (name := re.match(r"`([a-z_]+)`", cells[0])):
            rows[name.group(1)] = cells
    return rows


def _leading(cell: str) -> int:
    found = re.match(r"\d+", cell)
    assert found, cell
    return int(found.group())


def test_the_sources_a_pass_polls_is_derived_from_the_defaults() -> None:
    """Fails when a default, a client's pace or a share of the pass moves the sources one
    pass polls away from the stated number, when a kind's quiet turn is stated to send no
    request, or when one run of an assigned source's worker starts fewer turns than one
    claim reads sources."""
    for kind in KINDS:
        assert kind.requests > 0, kind.name
        assert sources_a_pass_polls(kind) == kind.sources, kind.name
    assert ASSIGNED_UPSTREAM_CALLS > 0 and ASSIGNED_LOOM_OPS > 0
    assert ASSIGNED_TURNS_A_RUN >= _CLAIM_READS


def test_every_kind_has_its_case() -> None:
    """Fails when a kind of source, a crawl or a stored worker mode has no stated number,
    or when the file beside a kind's fixture no longer defines the case that counts it."""
    stored_modes = set(get_args(WorkerMode.__value__)) - {"live"}
    assert [kind.name for kind in KINDS] == list(_CASE_FILES)
    assert set(_CASE_FILES) == set(domain_sources.KINDS) | {"crawl"} | stored_modes
    for name in sorted(set(_CASE_FILES.values())):
        tree = ast.parse((_REPO / "tests" / "unit" / name).read_text())
        defined = {
            node.name
            for node in tree.body
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        assert _CASE in defined, name


def test_the_page_states_the_same_numbers() -> None:
    """Fails when the page's table states another request count, another number of
    sources a pass polls or another quota than the helper holds, says a kind covers a
    quota it is below, or lacks a kind's row."""
    rows = _rows()
    assert list(rows) == [kind.name for kind in KINDS] + ["assigned"]
    for kind in KINDS:
        _, requests, sources, against = rows[kind.name]
        quota = quota_of(kind)
        assert (_leading(requests), _leading(sources)) == (kind.requests, kind.sources), kind.name
        assert against.startswith("covers" if kind.sources >= quota else "below"), kind.name
        assert re.search(rf"\b{quota}\b", against), kind.name
    _, calls, turns, against = rows["assigned"]
    assert _leading(calls) == ASSIGNED_UPSTREAM_CALLS
    assert re.search(rf"\b{ASSIGNED_LOOM_OPS} Loom operations\b", calls)
    assert _leading(turns) == ASSIGNED_TURNS_A_RUN
    assert against.startswith("covers" if ASSIGNED_TURNS_A_RUN >= _CLAIM_READS else "below")
    assert re.search(rf"\b{_CLAIM_READS}\b", against)
