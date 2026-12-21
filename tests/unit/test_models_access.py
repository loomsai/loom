"""The wire form of a document's access list (`AccessListIn`): its bounds, the refusals
`to_domain` answers, and that no refusal echoes an entry."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pydantic
import pytest

from server.knowledge.api.models_access import (
    ACCESS_ENTRIES_WIRE_MAX,
    CHECKED_AT_SKEW_S,
    AccessListIn,
)
from server.knowledge.domain import access_list
from server.knowledge.domain.sources import AccessRefused

NOW = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
SECRET = "pat.secret@example.com"


def _wire(**fields: Any) -> AccessListIn:
    return AccessListIn.model_validate({"checked_at": NOW.isoformat(), **fields})


def test_a_list_is_stored_with_its_entries_and_its_time_in_utc() -> None:
    """Fails when an entry is dropped, `anyone` is lost, or the time keeps the worker's
    offset: lists compare their times as UTC strings."""
    east = timezone(timedelta(hours=5))
    sent = _wire(
        emails=["ann@example.com"],
        groups=["eng@example.com"],
        domains=["example.com"],
        anyone=True,
        checked_at=(NOW - timedelta(hours=1)).astimezone(east).isoformat(),
    )
    stored = sent.to_domain(max_entries=10, now=NOW)
    assert stored.emails == ("ann@example.com",)
    assert stored.groups == ("eng@example.com",)
    assert stored.domains == ("example.com",)
    assert stored.anyone is True
    assert stored.checked_at == (NOW - timedelta(hours=1)).isoformat()
    assert access_list.from_json(access_list.to_json(stored)) == stored


def test_a_time_slightly_ahead_is_stored_as_now_and_one_further_ahead_is_refused() -> None:
    """Fails when a worker's clock a little ahead is refused, kept ahead (which would
    trust the list longer than its bound), or one far ahead is stored."""
    near = _wire(checked_at=(NOW + timedelta(seconds=CHECKED_AT_SKEW_S)).isoformat())
    assert near.to_domain(max_entries=10, now=NOW).checked_at == NOW.isoformat()
    far = _wire(checked_at=(NOW + timedelta(seconds=CHECKED_AT_SKEW_S + 1)).isoformat())
    with pytest.raises(AccessRefused) as refused:
        far.to_domain(max_entries=10, now=NOW)
    assert refused.value.reason == "checked_at"


def test_a_list_past_the_deployments_bound_is_refused() -> None:
    """Fails when the bound counts something other than emails, groups and domains, or a
    list at the bound is refused."""
    at_bound = _wire(emails=["a@example.com"], groups=["g"], domains=["example.com"])
    assert access_list.entry_count(at_bound.to_domain(max_entries=3, now=NOW)) == 3
    with pytest.raises(AccessRefused) as refused:
        at_bound.to_domain(max_entries=2, now=NOW)
    assert refused.value.reason == "too_many_entries"


@pytest.mark.parametrize(
    "fields",
    [
        {"emails": [SECRET], "checked_at": "2030-05-01T12:00:00"},  # no offset
        {"emails": [SECRET], "owner": SECRET},  # a key the wire does not take
        {"emails": [SECRET, ""]},  # an empty entry
        {"emails": [SECRET + "x" * 320]},  # an entry past its bound
        {"emails": [SECRET], "unread": True},
    ],
)
def test_a_malformed_list_is_refused_without_echoing_an_entry(fields: dict[str, Any]) -> None:
    """Fails when a malformed list is accepted, or the refusal repeats what was sent."""
    with pytest.raises(pydantic.ValidationError) as refused:
        _wire(**fields)
    assert SECRET not in str(refused.value)
    assert SECRET not in str(refused.value.errors(include_url=False, include_input=False))


def test_no_time_is_refused() -> None:
    """Fails when a list without `checked_at` is taken: its age could not be judged."""
    with pytest.raises(pydantic.ValidationError):
        AccessListIn.model_validate({"emails": ["ann@example.com"]})


def test_the_wire_bound_stops_a_huge_list_before_it_is_read_whole() -> None:
    """Fails when a list past the wire bound is taken."""
    with pytest.raises(pydantic.ValidationError):
        _wire(groups=["g"] * (ACCESS_ENTRIES_WIRE_MAX + 1))
