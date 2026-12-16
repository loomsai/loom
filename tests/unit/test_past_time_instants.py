"""The instants of a read of the past: one conversion of an instant to a version bound,
the resolution of a request's time fields, its two refusals and the settle window."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from server.core import past_time
from server.core.errors import (
    AsOfAmbiguousError,
    KnownAsOfInFutureError,
    ValidationError,
    error_class,
)
from server.core.past_time import (
    CLOCK_MARGIN_S,
    Instants,
    bound_time,
    record_bound_ns,
    resolve_instants,
    settle_seconds,
)
from server.settings import settings

NOW = datetime(2026, 3, 4, 10, 0, 0, tzinfo=UTC)
PAST = NOW - timedelta(days=30)


def test_record_bound_is_last_ns_of_microsecond() -> None:
    """A floored bound drops a version stamped inside the microsecond asked; a bound of
    the next microsecond keeps a version stamped after it."""
    t = datetime(2026, 9, 12, 6, 45, 0, 123456, tzinfo=UTC)
    whole_us = int(t.replace(microsecond=0).timestamp()) * 1_000_000 + 123456
    assert record_bound_ns(t) == whole_us * 1_000 + 999
    assert record_bound_ns(t + timedelta(microseconds=1)) == record_bound_ns(t) + 1_000
    # A naive value is UTC, and an offset names the same instant.
    assert record_bound_ns(t.replace(tzinfo=None)) == record_bound_ns(t)
    assert record_bound_ns(datetime(1970, 1, 1)) == 999
    # Integer arithmetic holds at both ends of `datetime`, where a float would not.
    assert record_bound_ns(datetime.max) == 253_402_300_799_999_999_999
    assert record_bound_ns(datetime.min) == -62_135_596_800_000_000_000 + 999
    for instant in (datetime.min, datetime.max, t, datetime(1969, 12, 31, 23, 59, 59, 999999)):
        aware = instant if instant.tzinfo else instant.replace(tzinfo=UTC)
        assert bound_time(record_bound_ns(instant)) == aware
        assert bound_time(record_bound_ns(instant) - 999) == aware
    assert bound_time(999).tzinfo is UTC


def test_future_record_time_refused() -> None:
    """A record time later than now by more than the clock margin is refused, on each
    field that names one; inside the margin it is another server's clock and passes."""
    inside = NOW + timedelta(seconds=CLOCK_MARGIN_S)
    outside = inside + timedelta(microseconds=1)
    got = resolve_instants(known_as_of=inside, now=NOW)
    assert got is not None and got.record_ns == record_bound_ns(inside)
    for fields, named in (
        ({"known_as_of": outside}, "known_as_of"),
        ({"as_of": outside, "as_of_basis": "knowledge_time"}, "as_of"),
        ({"version": record_bound_ns(inside) + 1}, "version"),
    ):
        with pytest.raises(KnownAsOfInFutureError) as refused:
            resolve_instants(now=NOW, **fields)  # type: ignore[arg-type]
        assert named in refused.value.message and "at or before now" in refused.value.message
    assert KnownAsOfInFutureError.code == "KNOWN_AS_OF_IN_FUTURE"
    assert isinstance(refused.value, ValidationError) and refused.value.status_code == 422
    assert error_class("KNOWN_AS_OF_IN_FUTURE", 422) == ("input", False)
    # A world time in the future is a question about a later date, not a refusal.
    later = NOW + timedelta(days=400)
    world = resolve_instants(as_of=later, now=NOW)
    assert world is not None and world.world == later
    both = resolve_instants(known_as_of=PAST, as_of=later, now=NOW)
    assert both is not None and both.world == later


def test_ambiguous_basis_refused() -> None:
    """Two fields that each name the record time are refused, never resolved by picking
    one; the message says what to send."""
    with pytest.raises(AsOfAmbiguousError) as basis:
        resolve_instants(known_as_of=PAST, as_of_basis="knowledge_time", now=NOW)
    assert "known_as_of" in basis.value.message and "as_of_basis" in basis.value.message
    with pytest.raises(AsOfAmbiguousError):
        resolve_instants(known_as_of=PAST, as_of=PAST, as_of_basis="knowledge_time", now=NOW)
    for fields in ({"known_as_of": PAST}, {"as_of": PAST}, {"known_as_of": PAST, "as_of": PAST}):
        with pytest.raises(AsOfAmbiguousError) as version:
            resolve_instants(version=record_bound_ns(PAST), now=NOW, **fields)  # type: ignore[arg-type]
        assert "version" in version.value.message
    assert AsOfAmbiguousError.code == "AS_OF_AMBIGUOUS"
    assert isinstance(version.value, ValidationError) and version.value.status_code == 422
    assert error_class("AS_OF_AMBIGUOUS", 422) == ("input", False)


def test_each_request_shape_resolves_to_its_clock() -> None:
    """The table of time fields: fails when a shape reads the wrong clock or loses its
    world time."""
    assert resolve_instants(now=NOW) is None
    assert resolve_instants(as_of_basis="knowledge_time", now=NOW) is None
    assert resolve_instants(known_as_of=PAST, now=NOW) == Instants(
        "record", record_bound_ns(PAST), None, record_defaulted=False, settled=True
    )
    world = PAST - timedelta(days=3)
    assert resolve_instants(known_as_of=PAST, as_of=world, now=NOW) == Instants(
        "both", record_bound_ns(PAST), world, record_defaulted=False, settled=True
    )
    assert resolve_instants(known_as_of=PAST, as_of=world, as_of_basis="valid_time", now=NOW) == (
        Instants("both", record_bound_ns(PAST), world)
    )
    stamp = record_bound_ns(PAST) - 417
    assert resolve_instants(version=stamp, now=NOW) == Instants("record", stamp, version=stamp)
    # A naive world time is UTC.
    naive = resolve_instants(as_of=world.replace(tzinfo=None), now=NOW)
    assert naive is not None and naive.world == world


def test_knowledge_time_basis_is_record_clock() -> None:
    """`as_of` with `as_of_basis="knowledge_time"` is the record time: fails when it is
    read as a world time, or when the read defaults the record time to now."""
    got = resolve_instants(as_of=PAST, as_of_basis="knowledge_time", now=NOW)
    assert got == Instants("record", record_bound_ns(PAST), None, record_defaulted=False)


def test_defaulted_record_time_is_settled() -> None:
    """A world question with no record time reads what is held now: settled, though
    now is inside the settle window. A named record time inside the window is not."""
    world = resolve_instants(as_of=PAST, now=NOW)
    assert world == Instants(
        "world", record_bound_ns(NOW), PAST, record_defaulted=True, settled=True
    )
    edge = NOW - timedelta(seconds=settle_seconds())
    at_edge = resolve_instants(known_as_of=edge, now=NOW)
    inside = resolve_instants(known_as_of=edge + timedelta(microseconds=1), now=NOW)
    assert at_edge is not None and at_edge.settled
    assert inside is not None and not inside.settled and not inside.record_defaulted


def test_settle_is_sum_of_named_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settle window is the read deadline, the write deadline and the clock margin,
    and the margin is the erasure ledger's: fails when either drifts."""
    from server.erasure.app.ledger_reads import LEDGER_CLOCK_MARGIN_S

    assert CLOCK_MARGIN_S == LEDGER_CLOCK_MARGIN_S == 60
    assert settle_seconds() == (
        settings.ch_timeout_read_s + settings.ch_timeout_write_s + CLOCK_MARGIN_S
    )
    monkeypatch.setattr(past_time.settings, "ch_timeout_read_s", 7.0)
    monkeypatch.setattr(past_time.settings, "ch_timeout_write_s", 11.0)
    assert settle_seconds() == 7.0 + 11.0 + CLOCK_MARGIN_S
