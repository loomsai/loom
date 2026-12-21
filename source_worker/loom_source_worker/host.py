"""One run of the document worker beside an account host.

The host's job calls `run_once` with the two functions of its tool channel. The run
reaches the upstream and Loom through them alone: it holds no credential, opens no
listener and starts no model turn. What needs a person is in the summary; raising a
notice from it is the job's work.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .host_backend import READER, CallTool, HostBackend, ListTools, guarded
from .loom_client import ToolCallerLoom
from .mapping import Mapping, digest, load
from .mapping_budget import MappingRefused
from .mapping_read import unsupported
from .sync import SyncLimits, TurnReport, run_turn
from .sync_types import ToolResult

log = logging.getLogger(__name__)

# The connection and the tool the host's `call_tool` is given for a Loom op: the
# server's generic op tool, called as the host identity. It is never a source.
LOOM_REF = "loom"
LOOM_OP_TOOL = "loom_op"
# What a request holds around a put's arguments: the op tool's own arguments, the org
# and the channel's frame.
PUT_HEADROOM_BYTES = 4096
# The profile digests one claim names at most.
MAX_MAPPINGS = 64


@dataclass(frozen=True)
class HostLimits:
    """`turns`: the turns one run starts at most. `documents_per_turn`: the uploads one
    turn sends at most. `request_bytes`: the longest request the host's channel
    carries; None for a channel with no cap."""

    turns: int = 8
    documents_per_turn: int = 40
    request_bytes: int | None = None


@dataclass(frozen=True)
class RunSummary:
    """What one run did. `turns` are the turns it ran, in order. `attention` names the
    sources that wait for a person, as the claim that found nothing due answered them.
    `served` is false when the server does not serve the turn ops."""

    turns: list[TurnReport] = field(default_factory=list)
    attention: list[dict[str, str]] = field(default_factory=list)
    served: bool = True


def load_mappings(directory: Path) -> dict[str, Mapping]:
    """The read mappings of `directory`, one a `*.json` file, by digest. A file that
    is no mapping raises `ValueError` naming the file (`MappingRefused`, with the file
    before its key path, for one over the complexity budget), and so do more mappings
    than a claim names. A mapping that holds a feature this worker does not run is left
    out with a warning: no claim names its digest, so its source waits for a worker
    that runs it, as one with no worker does."""
    mappings: dict[str, Mapping] = {}
    for path in sorted(directory.glob("*.json")):
        try:
            mapping = load(path.read_bytes())
        except MappingRefused as e:
            raise MappingRefused(e.rule, f"{path.name}:{e.where}") from None
        except ValueError as e:
            raise ValueError(f"mapping {path.name} is refused: {e}") from None
        if missing := unsupported(mapping):
            log.warning(
                "mapping %s is left out: this worker does not run %s", path.name, ", ".join(missing)
            )
            continue
        mappings[digest(mapping)] = mapping
    if len(mappings) > MAX_MAPPINGS:
        raise ValueError(f"a worker holds at most {MAX_MAPPINGS} mappings")
    return mappings


async def run_once(
    *,
    call_tool: CallTool,
    list_tools: ListTools,
    mappings_dir: Path,
    allowed_refs: Iterable[str],
    org: str,
    home_namespace: str,
    limits: HostLimits,
) -> RunSummary:
    """Run turns of the sources assigned to the host identity in `home_namespace` until
    none is due, a turn stops short of its last commit, or `limits.turns` ran.
    `call_tool` and `list_tools` are the host's functions; `allowed_refs` are the
    connections the host allowed for indexing."""
    mappings = load_mappings(mappings_dir)
    if not mappings:
        # A claim names at least one digest: without a mapping nothing can be claimed.
        return RunSummary()

    async def loom_op(request: dict[str, Any]) -> ToolResult:
        return await guarded(call_tool, LOOM_REF, LOOM_OP_TOOL, request)

    backend = HostBackend(
        call_tool,
        list_tools,
        mappings=mappings,
        allowed_refs=frozenset(allowed_refs) - {LOOM_REF},
        home_namespace=home_namespace,
    )
    most = limits.request_bytes
    sync_limits = SyncLimits(
        documents_per_turn=limits.documents_per_turn,
        max_put_bytes=None if most is None else most - PUT_HEADROOM_BYTES,
    )
    turns: list[TurnReport] = []
    while len(turns) < limits.turns:
        report = await run_turn(
            ToolCallerLoom(loom_op, org=org),
            backend,
            readers=[READER],
            digests=sorted(mappings),
            limits=sync_limits,
            now=asyncio.get_running_loop().time,
        )
        if report.outcome == "unavailable":
            return RunSummary(turns, served=False)
        if report.outcome == "none":
            return RunSummary(turns, report.attention)
        turns.append(report)
        if report.outcome != "done":
            # The claim was lost or the server refused an op: the next run claims again.
            break
    return RunSummary(turns)
