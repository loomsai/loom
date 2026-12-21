"""An audio or video artifact read through the extraction contract: its text is in a
`transcript` object, never in blocks or tables, its coverage counts seconds, and it names
only a transcript's losses."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.knowledge.domain.extract import MEDIA_LOST, InvalidArtifact, parse_artifact


def _media(**changes: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "schema_version": 1,
        "format": "audio",
        "parser": "stub-transcriber",
        "parser_version": "1",
        "coverage": {"unit": "seconds", "total": 60, "extracted": 60, "lost": []},
        "blocks": [],
        "transcript": {"turns": [{"speaker": "", "start": 0, "end": 2, "text": "hello"}]},
    }
    d.update(changes)
    return d


def _parse(d: dict[str, Any], fmt: str = "audio") -> Any:
    return parse_artifact(json.dumps(d).encode(), fmt=fmt, max_bytes=1 << 20)


def test_an_audio_artifact_keeps_its_transcript() -> None:
    a = _parse(_media())
    assert a.transcript == _media()["transcript"] and a.blocks == ()
    assert a.to_dict()["transcript"] == a.transcript
    video = _parse(_media(format="video"), fmt="video")
    assert video.transcript is not None


def _without(key: str) -> dict[str, Any]:
    d = _media()
    del d[key]
    return d


@pytest.mark.parametrize(
    ("artifact", "message"),
    [
        (_without("transcript"), "artifact.transcript: is not an object"),
        (_media(transcript=[]), "artifact.transcript: is not an object"),
        (
            _media(blocks=[{"id": "b0", "type": "paragraph", "text": "hello"}]),
            "artifact.blocks: a media artifact holds its text in transcript",
        ),
        (_media(tables=[]), "artifact.tables: a media artifact holds no tables"),
        (
            _media(coverage={"unit": "turns", "total": 1, "extracted": 1}),
            "coverage.unit: a media artifact counts seconds",
        ),
        (
            _media(coverage={"unit": "seconds", "total": 60, "extracted": 60, "lost": ["pages"]}),
            "coverage.lost: 'pages' is not a media capability",
        ),
        (_media(transcript={"turns": [{"text": "\ud800"}]}), "Unicode"),
    ],
)
def test_a_media_artifact_out_of_its_form_is_refused(
    artifact: dict[str, Any], message: str
) -> None:
    with pytest.raises(InvalidArtifact, match=message.replace(".", r"\.")):
        _parse(artifact)


def test_another_formats_transcript_is_dropped_like_any_unknown_key() -> None:
    pdf = {
        **_media(format="pdf"),
        "coverage": {"unit": "pages", "total": 1, "extracted": 1},
        "blocks": [{"id": "b0", "type": "paragraph", "text": "x"}],
    }
    a = _parse(pdf, fmt="pdf")
    assert a.transcript is None and "transcript" not in a.to_dict()


def test_a_lost_capability_makes_the_artifact_incomplete() -> None:
    lost = _parse(
        _media(coverage={"unit": "seconds", "total": 60, "extracted": 60, "lost": ["visual"]})
    )
    assert not lost.coverage.complete
    assert _parse(_media()).coverage.complete
    assert MEDIA_LOST == ("speakers", "word_times", "word_confidence", "visual")
