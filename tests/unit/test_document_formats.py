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


def test_an_extension_is_read_from_the_base_name() -> None:
    assert df.extension_of("src/Inventory.PY") == "py"
    assert df.extension_of("archive.v2/README") == ""
    assert df.extension_of("notes") == ""
    assert df.format_of("archive.v2/report") == df.DEFAULT_FORMAT


def test_no_extractor_route_names_a_transcript() -> None:
    assert df.route_key("transcript") == ""
    assert df.route_key("text/vtt") == ""
    assert "transcript" not in df.KNOWN_FORMATS


def test_the_names_of_a_transcript() -> None:
    assert df.names_of("transcript") == (["transcript.json", "vtt"], ["text/vtt"])


MEDIA_NAMES = {
    "mp3": "audio",
    "m4a": "audio",
    "aac": "audio",
    "oga": "audio",
    "ogg": "audio",
    "opus": "audio",
    "wav": "audio",
    "flac": "audio",
    "weba": "audio",
    "mp4": "video",
    "m4v": "video",
    "mov": "video",
    "webm": "video",
}
MEDIA_TYPES = {
    "audio/mpeg": "audio",
    "audio/mp4": "audio",
    "audio/x-m4a": "audio",
    "audio/ogg": "audio",
    "audio/wav": "audio",
    "audio/webm": "audio",
    "audio/flac": "audio",
    "video/mp4": "video",
    "video/webm": "video",
    "video/quicktime": "video",
}


@pytest.mark.parametrize(("ext", "fmt"), MEDIA_NAMES.items())
def test_a_media_extension_names_audio_or_video(ext: str, fmt: str) -> None:
    assert df.format_of(f"talk.{ext}") == fmt
    assert df.format_of(f"Talk.{ext.upper()}", "text/plain") == fmt, "the extension first"


@pytest.mark.parametrize(("media_type", "fmt"), MEDIA_TYPES.items())
def test_a_media_type_names_audio_or_video(media_type: str, fmt: str) -> None:
    assert df.format_of("talk", media_type) == fmt
    assert df.format_of("talk", f"{media_type.upper()}; codecs=x") == fmt


def test_a_documents_name_comes_before_a_media_type_and_a_declared_format_before_both() -> None:
    assert df.format_of("notes.md", "audio/mpeg") == "markdown"
    assert df.format_of("talk") == df.DEFAULT_FORMAT
    assert df.format_of("talk.mp3", declared="audio") == "audio"
    assert df.format_of("notes.md", declared="video") == "video"
    assert df.format_of("talk.mp3", declared="text") == "text"
    with pytest.raises(ValueError, match="unknown format"):
        df.format_of("talk.mp3", declared="speech")


def test_a_routed_media_type_serves_a_documents_format_or_audio_or_video() -> None:
    assert df.routed_format_of("Text/Markdown; charset=utf-8") == "markdown"
    assert df.routed_format_of("audio/x-m4a") == "audio"
    assert df.routed_format_of("Video/QuickTime") == "video"
    assert df.routed_format_of("text/vtt") == "", "a server format takes no route"
    assert df.routed_format_of("audio") == "" and df.routed_format_of("audio/x-unknown") == ""


def test_audio_and_video_are_route_keys_as_routing_reads_them() -> None:
    assert df.route_key("audio") == "audio" and df.route_key("video") == "video"
    assert df.route_key("Video/MP4; codecs=x") == "video/mp4"
    assert df.route_key("audio/x-unknown") == ""
    assert df.route_key("Audio") == ""


def test_only_a_documents_route_serves_documents() -> None:
    assert df.serves_documents("pdf") and df.serves_documents("application/pdf")
    assert not any(map(df.serves_documents, ["audio", "video", "audio/mpeg", "video/mp4"]))


def test_audio_and_video_are_no_extractors_formats() -> None:
    """An extractor's formats stay the documents': a transcriber is routed apart."""
    assert not set(df.MEDIA_FORMATS) & set(df.KNOWN_FORMATS)


def test_the_names_of_audio_and_video() -> None:
    exts, types = df.names_of("audio")
    assert exts == sorted(e for e, f in MEDIA_NAMES.items() if f == "audio")
    assert types == sorted(t for t, f in MEDIA_TYPES.items() if f == "audio")
    assert df.names_of("video") == (
        ["m4v", "mov", "mp4", "webm"],
        ["video/mp4", "video/quicktime", "video/webm"],
    )


def test_read_format_is_format_of_or_nothing_for_a_refused_name() -> None:
    assert df.read_format("call.m4a", "", "") == "audio"
    assert df.read_format("notes", "text/markdown", "") == "markdown"
    assert df.read_format("report.doc") == ""  # a legacy Office name
    assert df.read_format("notes.md", "", "spreadsheet") == ""  # an unknown declared format
