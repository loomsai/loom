"""An uploaded transcript reads each person on its namespace's attribution opt-out list as
`Participant` (`ingest_run._opted_out`), their name and email out of its participants and
every word kept; an upload whose list cannot be read answers 503 and is retried, never
stored naming a person the list may hold."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from server.core.errors import BackendUnavailableError
from server.knowledge.app import attribution_optout, ingest_run
from server.knowledge.app import media as app_media
from server.knowledge.domain import media, transcript_upload
from server.knowledge.domain.attribution_optout import OptOut, entry_of
from tests.unit import speaker_world as sw

URI = "uploads/weekly-planning"
JOB = {"org": sw.ORG, "namespace": sw.NS, "source_uri": URI, "format": "transcript"}
AT = datetime(2026, 11, 3, tzinfo=UTC)


def _converted() -> tuple[transcript_upload.Converted, str]:
    d = sw.meeting(URI, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
    return transcript_upload.Converted(d.text, d.turn_map, turns=2, blank=0), d.row.title


def _listing(monkeypatch: pytest.MonkeyPatch, *people: str) -> None:
    listed = OptOut(sw.ORG, tuple(entry_of(sw.ORG, p, actor="", at=AT) for p in people))

    async def read(org: str, ns: str) -> OptOut:
        assert (org, ns) == (sw.ORG, sw.NS)
        return listed

    monkeypatch.setattr(attribution_optout, "read", read)


async def test_a_listed_persons_turns_read_participant(monkeypatch: pytest.MonkeyPatch) -> None:
    _listing(monkeypatch, sw.EMAIL)
    c, title = _converted()

    out = await ingest_run._opted_out(JOB, c, title)

    assert out.text == f"Participant: {sw.SHIP}\n\nBen Ode: {sw.DEMO}"
    assert out.turn_map.participants == (sw.BEN,) and out.turns == c.turns


async def test_an_upload_that_names_no_listed_person_is_kept_as_converted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _listing(monkeypatch, "cy@acme.com")
    c, title = _converted()
    assert await ingest_run._opted_out(JOB, c, title) is c


async def test_an_unreadable_list_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(org: str, ns: str) -> OptOut:
        raise attribution_optout.OptOutUnreadable("RuntimeError")

    monkeypatch.setattr(attribution_optout, "read", unreadable)
    c, title = _converted()
    with pytest.raises(BackendUnavailableError) as e:
        await ingest_run._opted_out(JOB, c, title)
    assert e.value.status_code == 503 and e.value.extra["reason"] == "optout_unreadable"


async def test_an_unreadable_list_makes_a_transcribed_job_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paid transcript is never failed for a list that is down: its job waits, the
    attempt refunded."""

    async def unreadable(org: str, ns: str) -> OptOut:
        raise attribution_optout.OptOutUnreadable("RuntimeError")

    monkeypatch.setattr(attribution_optout, "read", unreadable)
    c, title = _converted()
    with pytest.raises(app_media.Waiting) as e:
        await ingest_run._opted_out({**JOB, "format": "audio"}, c, title)
    assert e.value.wait.code is media.Waits.OPTOUT_UNREADABLE
