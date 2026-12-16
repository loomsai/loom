"""Health names each extractor route that takes a checked format (DOCX, HTML, PDF) and
does not detect hidden text (`extractors.refresh_hidden_text_routes`,
`hidden_text_missing`, the `extractor_hidden_text_missing` problem).

A defect these fail on: a route without the capability left out of health, a route that
declares it named anyway, a route named by its URL (a URL setting is a secret), a service
nobody could read reported as lacking it, a format the service does not take named, and
a problem collector that reads the network. CH-free; no service is called.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.knowledge.app import extractors
from server.knowledge.app.extractors import Capabilities, ExtractorUnavailable
from server.observability.problems import HealthState, collect_problems
from server.settings import settings

URL = "http://extractor.internal:8790"


@pytest.fixture
def declared(monkeypatch: pytest.MonkeyPatch, settings_override: Any) -> Iterator[dict[str, Any]]:
    """What the service at each URL declares: Capabilities, or an exception to raise."""
    answers: dict[str, Any] = {}
    settings_override(document_extractor_url=URL, document_extractors_json="{}")

    async def capabilities(url: str) -> Capabilities:
        answer = answers[url]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(extractors, "capabilities", capabilities)
    monkeypatch.setattr(extractors, "_hidden_routes", None)
    yield answers


def _caps(formats: set[str], hidden_text: bool) -> Capabilities:
    return Capabilities("ref", frozenset(formats), 1 << 20, hidden_text)


def _problems(missing: tuple[str, ...] | None) -> list[Any]:
    state = HealthState(extractor_hidden_text_missing=missing)
    return [
        p for p in collect_problems(settings, state) if p.code == "extractor_hidden_text_missing"
    ]


async def test_a_route_without_the_capability_is_named_with_its_formats(
    declared: dict[str, Any],
) -> None:
    declared[URL] = _caps({"docx", "pdf", "xlsx"}, hidden_text=False)

    await extractors.refresh_hidden_text_routes()

    missing = extractors.hidden_text_missing()
    assert missing == ("LOOM_DOCUMENT_EXTRACTOR_URL (docx, pdf)",)
    (problem,) = _problems(missing)
    assert problem.severity == "warn"
    assert "LOOM_DOCUMENT_EXTRACTOR_URL (docx, pdf)" in problem.message
    assert URL not in problem.message and "extractor.internal" not in problem.message


async def test_a_route_that_declares_it_is_not_named(declared: dict[str, Any]) -> None:
    declared[URL] = _caps({"docx", "html", "pdf"}, hidden_text=True)

    await extractors.refresh_hidden_text_routes()

    assert extractors.hidden_text_missing() == ()
    assert _problems(extractors.hidden_text_missing()) == []
    (route,) = extractors.hidden_text_routes() or ()
    assert (route.formats, route.hidden_text) == (("docx", "html", "pdf"), True)


async def test_a_service_that_takes_no_checked_format_is_no_route(
    declared: dict[str, Any],
) -> None:
    declared[URL] = _caps({"xlsx", "pptx"}, hidden_text=False)

    await extractors.refresh_hidden_text_routes()

    assert extractors.hidden_text_routes() == ()
    assert extractors.hidden_text_missing() == ()


async def test_a_service_not_read_is_unknown_not_missing(declared: dict[str, Any]) -> None:
    declared[URL] = ExtractorUnavailable("connection refused")

    await extractors.refresh_hidden_text_routes()

    (route,) = extractors.hidden_text_routes() or ()
    assert route.hidden_text is None
    assert extractors.hidden_text_missing() == ()


def test_before_the_first_refresh_nothing_is_known(declared: dict[str, Any]) -> None:
    assert extractors.hidden_text_routes() is None
    assert extractors.hidden_text_missing() is None
    assert _problems(None) == []


def test_the_collector_reads_the_state_it_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """`collect_problems` stays pure: the problem comes from the state, and no
    service is read to make it."""

    async def no_reads(url: str) -> Capabilities:
        raise AssertionError("the collector read a service")

    monkeypatch.setattr(extractors, "capabilities", no_reads)

    (problem,) = _problems(('LOOM_DOCUMENT_EXTRACTORS_JSON["pdf"] (pdf)',))
    assert 'LOOM_DOCUMENT_EXTRACTORS_JSON["pdf"] (pdf)' in problem.message
