"""The format a source is read as: a transcript upload by its name or media type, which the
server converts itself and no extractor route may name."""

from __future__ import annotations

import pytest

from server.core import document_formats as df


@pytest.mark.parametrize(
    ("name", "media_type", "declared"),
    [
        ("call.transcript.json", "", ""),
        ("Call.Transcript.JSON", "application/json", ""),
        ("call.vtt", "", ""),
        ("call", "text/vtt; charset=utf-8", ""),
        ("call.json", "", "transcript"),
    ],
)
def test_a_transcript_is_named_by_its_name_media_type_or_declared_format(
    name: str, media_type: str, declared: str
) -> None:
    assert df.format_of(name, media_type, declared) == "transcript"
    assert df.format_of(name, media_type, declared) in df.SERVER_FORMATS


def test_other_names_keep_their_formats() -> None:
    assert df.format_of("call.json") == df.DEFAULT_FORMAT
    assert df.format_of("notes.md", "text/vtt") == "markdown"
    assert df.format_of("notes.vtt", "", "markdown") == "markdown"
    with pytest.raises(ValueError, match="unknown format"):
        df.format_of("call.vtt", "", "webvtt")


def test_no_extractor_route_names_a_transcript() -> None:
    assert df.route_key("transcript") == ""
    assert df.route_key("text/vtt") == ""
    assert "transcript" not in df.KNOWN_FORMATS


def test_the_names_of_a_transcript() -> None:
    assert df.names_of("transcript") == (["transcript.json", "vtt"], ["text/vtt"])
