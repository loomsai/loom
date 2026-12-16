"""How a decision's answer reached Loom, as `decision.record` stores it: the server
decides from the transport, the consumer and the run's person, never from the body
alone, and names `answered_via` in `ignored_args` whenever it does not store what the
body said."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.app import answer_provenance as ap
from server.memory.domain.decision_provenance import (
    ANSWERED_VIA,
    PERSON_ANSWERED,
    DecisionProvenance,
    known_answered_via,
)
from server.observability import invocation
from server.observability.consumer import CLI_AGENT_CONSUMER, CLI_CONSUMER
from tests.unit.principals import acting_as, principal

MAYA = "Maya@Example.com"
# run_state.actor holds the folded label, as `label_actor` stamps it.
MAYA_RUN = "human:maya@example.com"


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The run person of each run id; a run absent here has no live-state row. Each read
    is recorded under the key `read:<run_id>`."""
    people: dict[str, str] = {"r-maya": MAYA_RUN, "r-sam": "human:sam@example.com"}

    async def run_person(org: str, namespace: str, run_id: str) -> str:
        people[f"read:{run_id}"] = namespace
        return people.get(run_id, "")

    monkeypatch.setattr(ap, "run_person", run_person)
    monkeypatch.setattr(ap, "current_consumer", lambda: "")
    return people


async def _provenance(
    body: str, run_id: str = "r-maya", **auth: Any
) -> tuple[DecisionProvenance, list[str]]:
    caller = principal("writer", subject=MAYA, service_account=False, **auth)
    with acting_as(caller):
        return await ap.record_provenance("acme", "shop", run_id, body)


@pytest.mark.asyncio
async def test_in_session_on_the_callers_own_run_is_stored_for_its_person(
    runs: dict[str, str],
) -> None:
    got, ignored = await _provenance("in_session")
    assert ignored == []
    # The run's person, folded, is whom it was for; the maker is the token's principal.
    assert got == DecisionProvenance("in_session", MAYA_RUN, "", f"human:{MAYA}")
    assert runs["read:r-maya"] == "shop"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "run_id",
    [
        "r-sam",  # another person's run
        "r-none",  # a run with no live-state row vouches for no one
    ],
)
async def test_in_session_on_a_run_that_is_not_the_callers_is_not_stored(
    runs: dict[str, str], run_id: str
) -> None:
    assert await _provenance("in_session", run_id) == (DecisionProvenance(), ["answered_via"])


@pytest.mark.asyncio
@pytest.mark.parametrize("run_id", ["-", ""])
async def test_in_session_without_a_run_reads_nothing(runs: dict[str, str], run_id: str) -> None:
    assert await _provenance("in_session", run_id) == (DecisionProvenance(), ["answered_via"])
    assert not [k for k in runs if k.startswith("read:")]


@pytest.mark.asyncio
async def test_a_service_run_is_no_persons_answer(runs: dict[str, str]) -> None:
    """A `process:` run is any writer's to report on, so its own principal vouches for no
    person either."""
    runs["r-ci"] = "process:sa:ci"
    caller = principal("writer", subject="sa:ci", service_account=True)
    with acting_as(caller):
        got = await ap.record_provenance("acme", "shop", "r-ci", "in_session")
    assert got == (DecisionProvenance(), ["answered_via"])


@pytest.mark.asyncio
async def test_without_sign_in_no_run_vouches(runs: dict[str, str]) -> None:
    """With no auth every caller and every run's person is `-`: no one to address."""
    runs["r-anyone"] = "-"
    with acting_as(None):
        got = await ap.record_provenance("acme", "shop", "r-anyone", "in_session")
    assert got == (DecisionProvenance(), ["answered_via"])


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["dashboard", "cli", "http", "mcp", "agent_http", "IN_SESSION"])
async def test_any_other_body_value_is_not_stored_and_is_named(
    runs: dict[str, str], body: str
) -> None:
    assert await _provenance(body) == (DecisionProvenance(), ["answered_via"])
    assert not [k for k in runs if k.startswith("read:")]


@pytest.mark.asyncio
async def test_an_empty_body_names_nothing(runs: dict[str, str]) -> None:
    assert await _provenance("") == (DecisionProvenance(), [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "ignored"), [("", []), ("mcp", []), ("in_session", ["answered_via"])]
)
async def test_an_mcp_call_stores_mcp_whatever_the_body_says(
    runs: dict[str, str], body: str, ignored: list[str]
) -> None:
    with invocation.bind({"transport": "mcp"}):
        got = await _provenance(body)
    assert got == (DecisionProvenance(answered_via="mcp"), ignored)
    assert not [k for k in runs if k.startswith("read:")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("consumer", "want"), [(CLI_AGENT_CONSUMER, "agent_http"), (CLI_CONSUMER, "")]
)
async def test_the_command_line_in_an_agents_shell_stores_agent_http(
    runs: dict[str, str], monkeypatch: pytest.MonkeyPatch, consumer: str, want: str
) -> None:
    monkeypatch.setattr(ap, "current_consumer", lambda: consumer)
    with invocation.bind({"transport": "http"}):
        got = await _provenance("")
    assert got == (DecisionProvenance(answered_via=want), [])
    with invocation.bind({"transport": "http"}):
        forced, ignored = await _provenance("in_session")
    assert forced.answered_via == (want or "in_session")
    assert ignored == (["answered_via"] if want else [])


def test_a_stored_value_this_build_does_not_know_reads_empty() -> None:
    assert [known_answered_via(v) for v in ANSWERED_VIA] == list(ANSWERED_VIA)
    assert known_answered_via("telepathy") == ""
    assert known_answered_via(None) == ""
    assert PERSON_ANSWERED == {"dashboard", "cli", "in_session"} and PERSON_ANSWERED <= set(
        ANSWERED_VIA
    )
