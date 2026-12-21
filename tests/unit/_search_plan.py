"""Plans and stand-ins for tests of `search.query`'s sections.

`search_plan` builds the plan through `build_plan`, with the reads that depend on the
request's connection stood in by the fields a test names. The fan-out and the knowledge
scope are read as `build_plan` reads them, so a test that patches them reads its own.
Consent is not narrowed: a test that checks it patches `narrow_to` and calls the handler.
`section_plan` builds a plan by hand, for a test of the section runner.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, Literal
from unittest import mock

from server.core.read_envelope import Coverage, LegCoverage, fanout_coverage
from server.knowledge.api.models_conversations import ConversationSearchOutput
from server.memory.api.models_loom_search import SearchInput
from server.memory.app.loom_search.sections import SearchPlan, plan_filters
from server.memory.app.loom_search.tracker_leg import TrackerSearchPlan


class NoDeadline:
    """A deadline that never comes: every section is waited for."""

    def left(self) -> float:
        return math.inf


NO_DEADLINE = NoDeadline()

# The coverage of an answer a test builds by hand: every section it lists was searched.
SEARCHED = Coverage(complete=True, summary="")


async def search_plan(
    *,
    org: str,
    namespace: str,
    query: str,
    agent: str = "a",
    namespace_scope: Literal["this", "all_mine"] = "all_mine",
    repo_namespace: str = "",
    tracker_plan: TrackerSearchPlan | BaseException | None = None,
    narrowed: bool | None = None,
    **fields: Any,
) -> SearchPlan:
    """`build_plan`'s plan of a `SearchInput` of these fields. The code scope's
    repository namespace is `repo_namespace`, the tracker preparation answers
    `tracker_plan` (raises it, for an error), and the read is narrowed below the
    namespace when `narrowed` says so, by default when the bound request scope is."""
    from server.identity.app.request_scope import request_scope
    from server.memory.app.loom_search import plan
    from server.observability import capture_consent

    input = SearchInput(
        org=org,
        namespace=namespace,
        agent=agent,
        query=query,
        namespace_scope=namespace_scope,
        **fields,
    )

    async def repository(_org: str) -> str:
        return repo_namespace

    async def tracker(*_args: Any, **_kwargs: Any) -> TrackerSearchPlan | None:
        if isinstance(tracker_plan, BaseException):
            raise tracker_plan
        return tracker_plan

    async def no_consent(*_args: Any) -> None:
        return None

    scope = request_scope() if narrowed is None else SimpleNamespace(narrowed=narrowed)
    with (
        mock.patch.object(plan, "repo_namespace_in_scope", repository),
        mock.patch.object(plan, "prepare_tracker_search", tracker),
        mock.patch.object(plan, "request_scope", lambda: scope),
        mock.patch.object(capture_consent, "narrow_to", no_consent),
    ):
        return await plan.build_plan(input)


def plan_of(input: SearchInput, repo_namespace: str = "") -> SearchPlan:
    """A plan of `input` built by hand: its namespace alone, the code scope's repository
    namespace `repo_namespace`, no section prepared and the default similarity floor."""
    return SearchPlan(
        input=input,
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        query=input.query,
        top_k=input.top_k,
        namespace_scope="this",
        namespaces=(input.namespace,),
        namespaces_skipped=(),
        repo_namespace=repo_namespace,
        tracker=None,
        sections=frozenset(),
        narrowed=False,
        view="summary",
        knowledge=None,
        min_similarity=0.3,
        filters=plan_filters(input),
    )


def knowledge_plan(agent: str = "a", **fields: Any) -> SearchPlan:
    """A plan built by hand for the knowledge section's helpers: the caller `agent`, a
    `SearchInput` of `fields` in `acme`/`home`, and the default similarity floor."""
    return plan_of(SearchInput(org="acme", namespace="home", agent=agent, query="cache", **fields))


def section_plan(*names: str, **fields: Any) -> SearchPlan:
    """`plan_of` "deploy day" in acme/home, with `fields` in its input, running the
    sections `names` as caller `a`."""
    input = SearchInput(org="acme", namespace="home", query="deploy day", **fields)
    return dataclasses.replace(plan_of(input), agent="a", sections=frozenset(names))


def turns_found(hits: Sequence[Any] = ()) -> ConversationSearchOutput:
    """What a stand-in for the conversation search returns: `hits`, with the coverage
    block the search always finishes."""
    return ConversationSearchOutput(
        hits=list(hits), coverage=fanout_coverage("conversations", unread=[], hits=len(hits))
    )


def searched(*names: str) -> Coverage:
    """The coverage of an answer whose sections `names` were each searched."""
    legs = [LegCoverage(leg=name, state="searched") for name in names]
    return Coverage(complete=True, summary="", legs=legs)


# The corpora a stand-in answer may hold, in the order `search_sections` lists them.
_LEGS = ("memory", "knowledge", "profile", "conversations", "tracker", "live")


def answered(payload: dict[str, Any]) -> tuple[dict[str, Any], Coverage]:
    """What a stand-in for `search_sections` returns: `payload` and a coverage block
    with a searched leg for each section it holds."""
    return payload, searched(*(name for name in _LEGS if name in payload))


def held_back_text(payload: dict[str, Any]) -> str:
    """The text summary's clause for the hits `answer_first` held back in `payload`, read
    from coverage legs as `search_sections` builds them from its counts."""
    from server.memory.app.loom_search.answer_first import (
        HELD_BACK,
        held_back_note,
        held_back_of,
    )

    held: dict[str, dict[str, int]] = payload.get(HELD_BACK, {})
    legs = [{"leg": name, "held_back": held_back_of(counts)} for name, counts in held.items()]
    below = sum(counts.get("below_precision_floor", 0) for counts in held.values())
    coverage = {
        "legs": [{**leg, "held_back": leg["held_back"].model_dump()} for leg in legs],
        "trimmed": {"below_floor": below},
    }
    return held_back_note(coverage, payload["memory"])
