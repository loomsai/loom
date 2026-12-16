"""What the state gauges read from the domains.

The integrity census and the code-plane gauges need a few facts only a domain
holds: the knowledge plane's chunk-liveness predicate, the memory plane's key-slice
reads, the configured
repositories, the code-index state keys the tier-lag census reads and how it
counts them, the tier counts the `code_tier_failing` problem's snapshot holds and
the memory links behind their repositories. The composition root
(`server/wiring.py`) hands them in with `use_state_inputs`; everything but the
constants is a callable, read at every probe.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol


class CodeRepo(Protocol):
    @property
    def org(self) -> str: ...

    @property
    def namespace(self) -> str: ...

    @property
    def git_dir(self) -> str: ...

    @property
    def git_branch(self) -> str: ...


# A key of loom.memory after its org: namespace, agent, user_id, session_id, memory_key.
SliceKey = tuple[str, str, str, str, str]


class MemoryKeySlices(Protocol):
    """The memory plane's key-slice reads (`server.memory.store.key_slices`), as statements
    the census sends through the gauges' own client."""

    AGENT_KEY_AT_SQL: str

    def slice_bounds_where(
        self,
        org: str,
        after: SliceKey | None,
        upto: SliceKey | None,
        params: dict[str, Any],
    ) -> str: ...

    def slice_end_sql(
        self,
        org: str,
        after: SliceKey | None,
        rows: int,
        params: dict[str, Any],
        *,
        namespace_filter: str | None = None,
    ) -> str: ...

    def agent_keys_through_sql(
        self, org: str, after: SliceKey | None, upto: SliceKey, params: dict[str, Any]
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class StateInputs:
    # the knowledge plane's predicate for live `loom.chunks` rows of the org bound as
    # `{org:String}`, in the namespaces of the array the statement names (a WITH name)
    live_chunk_sql: Callable[[str], str]
    # the memory types that never get an embedding row (the memory plane's)
    unembedded_memory_types: tuple[str, ...]
    # the slice bound and key range the census walks loom.memory by, the repair walks'
    memory_key_slices: MemoryKeySlices
    # the configured code repositories this deployment indexes itself, as of the call
    code_repos: Callable[[], Sequence[CodeRepo]]
    # conditions in the repo config this process could not use; None before
    # the config was first read
    repos_config_errors: Callable[[], int | None]
    # the code_index_state keys the tier-lag census reads, beside the tier-health records
    code_lag_state_keys: tuple[str, ...]
    # per tier, the lag counts of the given entries' state rows ((org, namespace) ->
    # state key -> {"value", "updated_at"}): behind, measured, unmeasured and their orgs
    code_tier_lag_counts: Callable[[dict[tuple[str, str], Any]], Mapping[str, Mapping[str, int]]]
    # per tier the deployment runs, its entries, orgs and failing entries by (kind,
    # owner, severity), as this process last read them; None before the first read
    code_tier_counts: Callable[[], Mapping[str, Mapping[str, Any]] | None]
    # (repositories whose memory links trail their indexed head, code namespaces the
    # link pass follows), each None before the first read and with linking off
    code_link_counts: Callable[[], tuple[int | None, int | None]]
    # (repositories whose document anchors trail their indexed head, repositories whose
    # last anchor pass failed, the p95 seconds from the index reaching a commit to the
    # marks it raised), each None before the first read and with the worker off
    doc_anchor_counts: Callable[[], tuple[int | None, int | None, float | None]]


_inputs: StateInputs | None = None


def use_state_inputs(inputs: StateInputs | None) -> None:
    global _inputs
    _inputs = inputs


def state_inputs() -> StateInputs:
    if _inputs is None:
        raise RuntimeError("no state-gauge inputs are wired into this process")
    return _inputs
