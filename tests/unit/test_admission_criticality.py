"""The request pool sheds by the op's criticality (server/core/admission.py): batch past
admission_share_batch of the pool, background past admission_share_background,
interactive only when the pool is full, and every refusal counted under its class."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from server.core import admission
from server.core import settings_overrides as so
from server.core.admission import REQUESTS, Admission, Criticality, ServerBusyError
from server.core.errors import ValidationError
from server.settings import settings


@pytest.fixture(autouse=True)
def _pool(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "max_in_flight_requests", 10)
    monkeypatch.setattr(settings, "admission_share_batch", 0.5)
    monkeypatch.setattr(settings, "admission_share_background", 0.8)
    monkeypatch.setattr(settings, "storage", "clickhouse")
    yield
    assert admission.reading()["in_use"][REQUESTS] == 0


@pytest.fixture
def held() -> Iterator[list[Admission]]:
    """Admitted requests, each given back as the test ends."""
    taken: list[Admission] = []
    yield taken
    for adm in taken:
        adm.release()


def _take(held: list[Admission], criticality: Criticality) -> ServerBusyError | None:
    """One more request of this class: None when admitted (and held), else its refusal."""
    adm = Admission()
    try:
        adm.take(REQUESTS, criticality)
    except ServerBusyError as e:
        return e
    held.append(adm)
    return None


def _hold(held: list[Admission], n: int) -> None:
    for _ in range(n):
        assert _take(held, "interactive") is None


def _shed() -> dict[str, int]:
    return admission.reading()["shed_total"]


def test_batch_is_admitted_below_half_the_pool_and_shed_at_it(held: list[Admission]) -> None:
    _hold(held, 4)
    assert _take(held, "batch") is None  # 4 < 5
    before, refused = _shed(), admission.reading()["refused_total"][REQUESTS]
    e = _take(held, "batch")  # 5 in flight
    assert e is not None
    detail = e.to_detail()
    assert detail["code"] == "SERVER_BUSY" and detail["reason"] == REQUESTS
    assert detail["criticality"] == "batch"
    assert "shedding batch requests" in detail["message"] and str(e) == detail["message"]
    assert 1 <= detail["retry_after_s"] <= 3
    assert _shed()["batch"] == before["batch"] + 1
    # The pool's own refusal count keeps every request it refused.
    assert admission.reading()["refused_total"][REQUESTS] == refused + 1


def test_background_is_admitted_until_its_share_and_shed_past_it(held: list[Admission]) -> None:
    _hold(held, 5)
    for _ in range(3):  # 5, 6 and 7 in flight: under 8
        assert _take(held, "background") is None
    e = _take(held, "background")
    assert e is not None and e.extra["criticality"] == "background"


def test_interactive_is_refused_only_when_the_pool_is_full(held: list[Admission]) -> None:
    _hold(held, 8)
    assert _take(held, "interactive") is None
    assert _take(held, "interactive") is None
    before = _shed()["interactive"]
    e = _take(held, "interactive")
    assert e is not None and e.extra["criticality"] == "interactive"
    assert e.message == "this server is at its limit of in-flight requests; retry shortly"
    assert _shed()["interactive"] == before + 1


def test_shed_order(held: list[Admission]) -> None:
    """Under a flood batch is shed first and interactive last: of thirty arrivals, ten per
    class, interleaved and none ending, interactive is refused only once the pool is full,
    after batch and background were shed."""
    before = _shed()
    admitted: dict[str, int] = dict.fromkeys(admission.CRITICALITIES, 0)
    first_refused: list[str] = []
    for _ in range(10):
        for criticality in ("batch", "background", "interactive"):
            in_use = admission.reading()["in_use"][REQUESTS]
            if _take(held, criticality) is None:
                admitted[criticality] += 1
                continue
            if criticality == "interactive":
                assert in_use == 10
            if criticality not in first_refused:
                first_refused.append(criticality)
    assert first_refused == ["batch", "background", "interactive"]
    assert admitted == {"batch": 2, "background": 3, "interactive": 5}
    shed = {k: v - before[k] for k, v in _shed().items()}
    assert shed == {"batch": 8, "background": 7, "interactive": 5}


def test_a_pool_with_no_limit_sheds_nothing(
    monkeypatch: pytest.MonkeyPatch, held: list[Admission]
) -> None:
    monkeypatch.setattr(settings, "max_in_flight_requests", 0)
    for criticality in admission.CRITICALITIES:
        assert admission.shed_bound(criticality) is None
    for _ in range(30):
        for criticality in admission.CRITICALITIES:
            assert _take(held, criticality) is None


def test_the_bounds_round_down_and_an_idle_process_admits_any_class(
    monkeypatch: pytest.MonkeyPatch, held: list[Admission]
) -> None:
    assert admission.shed_bound("batch") == 5
    assert admission.shed_bound("background") == 8
    assert admission.shed_bound("interactive") is None
    monkeypatch.setattr(settings, "admission_share_batch", 0.0)
    assert admission.shed_bound("batch") == 1
    assert _take(held, "batch") is None
    assert _take(held, "batch") is not None
    monkeypatch.setattr(settings, "max_in_flight_requests", 3)
    monkeypatch.setattr(settings, "admission_share_batch", 0.5)
    assert admission.shed_bound("batch") == 1
    assert admission.shed_bound("background") == 2


def test_admits_says_whether_a_class_would_be_admitted_now(held: list[Admission]) -> None:
    _hold(held, 4)
    assert admission.admits("batch")
    _hold(held, 1)
    assert not admission.admits("batch")
    assert admission.admits("background") and admission.admits("interactive")
    _hold(held, 5)
    assert not admission.admits("background") and not admission.admits("interactive")


def test_a_nested_request_is_never_shed_or_counted(held: list[Admission]) -> None:
    _hold(held, 10)
    before = admission.reading()
    Admission(nested=True).take(REQUESTS, "batch")
    with admission.admitted(Admission(nested=True)):
        with admission.entry("batch"):
            pass
    assert admission.reading() == before


def test_a_held_slot_is_not_shed_by_class(held: list[Admission]) -> None:
    _hold(held, 5)
    stream = Admission()
    stream.take(admission.HELD, "batch")
    assert stream.slot == admission.HELD
    stream.release()


def test_an_mcp_entry_takes_its_slot_by_its_class(held: list[Admission]) -> None:
    _hold(held, 5)
    with admission.admitted(Admission()):
        with pytest.raises(ServerBusyError) as refused:
            with admission.entry("batch"):
                pass
        assert refused.value.extra["criticality"] == "batch"
        with admission.entry("background"):
            assert admission.reading()["in_use"][REQUESTS] == 6


def test_shedding_is_logged_at_most_once_per_interval(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, held: list[Admission]
) -> None:
    monkeypatch.setattr(admission, "_shed_logged_at", float("-inf"))
    _hold(held, 5)
    with caplog.at_level(logging.WARNING, logger=admission.__name__):
        for _ in range(3):
            assert _take(held, "batch") is not None
    lines = [r.getMessage() for r in caplog.records if r.name == admission.__name__]
    assert lines == ["admission: shedding batch requests (5 of 10 in use)"]


def test_the_shares_are_validated_together_on_a_live_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(so, "_applied", {})
    monkeypatch.setattr(so, "_started_with", {})
    with pytest.raises(ValidationError, match="at least LOOM_ADMISSION_SHARE_BATCH") as refused:
        so.check("admission_share_background", 0.3)
    assert refused.value.status_code == 422
    with pytest.raises(ValidationError, match="at least LOOM_ADMISSION_SHARE_BATCH"):
        so.check("admission_share_batch", 0.9)
    assert (settings.admission_share_batch, settings.admission_share_background) == (0.5, 0.8)
    assert so.check("admission_share_background", 0.5) == 0.5
    with pytest.raises(ValidationError):
        so.check("admission_share_batch", 1.5)
