"""Audio and video through a transcriber, as the server decides it without I/O: what a
route declares, the options a call is sent, the checks on a transcriber's transcript and
the losses the server counts itself, the turn map and record of a media document, the
job's media record, and when an ended source job is submitted again."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from loom_extractor.stt import pipeline
from server.knowledge.domain import media
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.extract import Artifact
from server.knowledge.domain.extract.artifact import Coverage
from server.knowledge.domain.transcript_upload import transcript_of

THRESHOLD = 0.6


def _caps(**changes: Any) -> media.MediaCapabilities:
    fields: dict[str, Any] = {
        "speakers": True,
        "word_times": True,
        "word_confidence": True,
        "languages": ("en", "de"),
        "max_media_seconds": 7_200,
        "backend": "local",
        "model": "transducer-0.6b-int8",
        "profile": "cpu",
        "options": ("language", "diarize", "max_media_seconds", "deadline_factor"),
    }
    return media.MediaCapabilities(**(fields | changes))


def _entry(**media_changes: Any) -> dict[str, Any]:
    block = {
        "speakers": True,
        "word_times": True,
        "word_confidence": True,
        "languages": ["en", "de"],
        "max_media_seconds": 7_200,
        "backend": "local",
        "model": "transducer-0.6b-int8",
        "profile": "cpu",
    }
    options = media_changes.pop(
        "options", ["language", "diarize", "max_media_seconds", "deadline_factor", "future"]
    )
    return {"format": "audio", "options": options, "media": block | media_changes}


def test_a_full_capabilities_entry_is_read_and_unknown_options_are_dropped() -> None:
    caps = media.media_capabilities_of(_entry())
    assert caps == _caps()
    assert media.media_capabilities_of(_entry(languages=["*"])) == _caps(languages=("*",))


def _entry_without(key: str) -> dict[str, Any]:
    entry = _entry()
    del entry["media"][key]
    return entry


@pytest.mark.parametrize(
    "entry",
    [
        _entry_without("profile"),
        _entry(max_media_seconds=0),
        _entry(max_media_seconds=True),
        _entry(backend="x"),
        _entry(languages=[]),
        _entry(languages=["english"]),
        _entry(speakers="yes"),
        _entry(model="a model"),
        _entry(options=["language", "diarize"]),
        {"format": "audio", "options": ["max_media_seconds"]},
    ],
)
def test_an_entry_missing_a_field_or_out_of_bounds_declares_nothing(entry: dict[str, Any]) -> None:
    assert media.media_capabilities_of(entry) is None


@pytest.mark.parametrize(
    ("raw", "field"),
    [
        ({"vocabulary": ["term"] * 101}, "vocabulary"),
        ({"vocabulary": ["t" * 65]}, "vocabulary"),
        ({"vocabulary": [""]}, "vocabulary"),
        ({"vocabulary": ["a\x07b"]}, "vocabulary"),
        ({"participants": [{"name": "Ana"}] * 1_001}, "participants"),
        ({"participants": [{"name": " "}]}, "participants[0].name"),
        ({"language": "english"}, "language"),
        ({"language": ""}, "language"),
        ({"diarize": "yes"}, "diarize"),
        ({"started_at": "2026-11-03T14:00:00"}, "started_at"),
        ({"recording_link": "http://example.com/rec"}, "recording_link"),
    ],
)
def test_options_out_of_bounds_name_the_field(raw: dict[str, Any], field: str) -> None:
    with pytest.raises(media.MediaOptionsInvalid) as e:
        media.parse_media_options(raw)
    assert str(e.value).startswith(f"{field}: ")


def _full_options() -> media.MediaOptions:
    return media.parse_media_options(
        {
            "language": "pt-BR",
            "diarize": False,
            "vocabulary": ["Loom", "acme"],
            "participants": [{"name": "Ana  Ruiz", "email": "Ana@Example.com"}],
            "recording_link": "https://example.com/rec/1?pwd=secret",
            "started_at": "2026-11-03T15:00:00+01:00",
        }
    )


def test_options_read_back_from_what_they_store() -> None:
    full = _full_options()
    assert full.participants == (Participant("Ana Ruiz", "ana@example.com", ""),)
    assert full.recording_link == "https://example.com/rec/1"
    assert full.started_at == datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
    assert media.parse_media_options(full.to_json()) == full
    empty = media.parse_media_options({})
    assert empty == media.MediaOptions() and empty.language == "auto"
    assert media.parse_media_options(empty.to_json()) == empty


def test_only_the_options_a_route_takes_are_sent() -> None:
    sent, ignored = media.request_options(
        media.MediaOptions(), _caps(), max_seconds=3_600, factor=1.5
    )
    assert sent == {
        "language": "auto",
        "diarize": "true",
        "max_media_seconds": "3600",
        "deadline_factor": "1.5",
    }
    assert ignored == ()
    bare = _caps(options=("max_media_seconds",))
    sent, ignored = media.request_options(
        media.MediaOptions(language="en"), bare, max_seconds=60, factor=1.0
    )
    assert sent == {"max_media_seconds": "60"} and ignored == ("language",)


def test_diarize_defaults_to_the_route_and_is_never_sent_on_without_speakers() -> None:
    quiet = _caps(speakers=False)
    sent, ignored = media.request_options(media.MediaOptions(), quiet, max_seconds=60, factor=1)
    assert sent["diarize"] == "false" and ignored == ()
    on = media.MediaOptions(diarize=True)
    sent, ignored = media.request_options(on, quiet, max_seconds=60, factor=1)
    assert sent["diarize"] == "false" and ignored == ("diarize",)
    off = media.MediaOptions(diarize=False)
    sent, ignored = media.request_options(off, _caps(), max_seconds=60, factor=1)
    assert sent["diarize"] == "false" and ignored == ()
    fixed = _caps(options=("max_media_seconds",))
    assert media.request_options(off, fixed, max_seconds=60, factor=1)[1] == ("diarize",)


def test_a_vocabulary_goes_only_where_the_route_takes_one_and_a_language_only_if_known() -> None:
    opts = media.MediaOptions(language="fr", vocabulary=("Loom", "a, b"))
    sent, ignored = media.request_options(opts, _caps(), max_seconds=60, factor=1)
    assert sent["language"] == "auto" and "vocabulary" not in sent
    assert ignored == ("language", "vocabulary")
    remote = _caps(languages=("*",), options=(*media.MEDIA_OPTIONS,))
    sent, ignored = media.request_options(opts, remote, max_seconds=60, factor=1)
    assert sent["language"] == "fr" and json.loads(sent["vocabulary"]) == ["Loom", "a, b"]
    assert ignored == ()


def test_the_bound_in_force_and_the_call_deadline() -> None:
    assert media.effective_max_seconds(14_400, _caps(max_media_seconds=7_200)) == 7_200
    assert media.effective_max_seconds(3_600, _caps()) == 3_600
    assert media.call_deadline_s(7_200, 1.0) == 7_500.0


def test_a_call_leaves_the_upload_and_probe_a_minute_at_the_bound() -> None:
    """The call's deadline counts from before the upload, the transcriber's from after the
    upload and its probe: at media of the bound's length, the call's slack less the
    transcriber's is what those two have, the 60 s `call_deadline_s` states."""
    assert media.CALL_SLACK_S - pipeline.DEADLINE_SLACK_S == 60


def _turn(speaker: str = "Speaker 1", start: float = 0.0, end: float = 2.0, **more: Any) -> dict:
    words = more.pop("words", [{"text": "hello", "start": start, "confidence": 0.9}])
    return {"speaker": speaker, "start": start, "end": end, "text": "hello", "words": words, **more}


def _artifact(*turns: dict[str, Any], total: int = 60, lost: tuple[str, ...] = (), **more: Any):
    transcript = {"turns": list(turns) or [_turn(), _turn("Speaker 2", 3.0, 4.0)], **more}
    return Artifact(
        format="audio",
        parser="stub-transcriber",
        parser_version="1",
        blocks=(),
        coverage=Coverage("seconds", total, total, lost=lost),
        transcript=transcript,
    )


def test_a_two_speaker_transcript_loses_nothing_and_names_what_made_it() -> None:
    upload, by = media.checked_transcript(_artifact(), _caps(), video=False, diarize=True)
    assert [t.speaker for t in upload.turns] == ["Speaker 1", "Speaker 2"]
    assert by == media.TranscribedBy(
        "local", "transducer-0.6b-int8", "cpu", ("speakers", "word_times", "word_confidence"), ()
    )


@pytest.mark.parametrize(
    ("artifact", "video", "diarize", "lost"),
    [
        (_artifact(), True, True, ("visual",)),
        (_artifact(_turn(""), _turn("", 3.0, 4.0)), False, False, ("speakers",)),
        (_artifact(_turn(), _turn(start=3.0, end=4.0)), False, True, ("speakers",)),
        (
            _artifact(_turn(words=[{"text": "hello", "confidence": 0.9}]), _turn("Speaker 2")),
            False,
            True,
            ("word_times",),
        ),
        (_artifact(_turn(words=[]), _turn("Speaker 2")), False, True, ("word_times",)),
        (
            _artifact(
                _turn(words=[{"text": "hello", "start": 0}]),
                _turn("Speaker 2", words=[{"text": "hi", "start": 3}]),
            ),
            False,
            True,
            ("word_confidence",),
        ),
        # What the artifact names is kept, in the vocabulary's order.
        (_artifact(lost=("word_times",)), True, True, ("word_times", "visual")),
    ],
)
def test_the_server_counts_each_loss_itself(
    artifact: Artifact, video: bool, diarize: bool, lost: tuple[str, ...]
) -> None:
    _, by = media.checked_transcript(artifact, _caps(), video=video, diarize=diarize)
    assert by.lost == lost
    assert not set(by.capabilities) & set(lost)


def test_a_route_without_speakers_loses_them_and_delivers_only_what_it_declares() -> None:
    _, by = media.checked_transcript(
        _artifact(), _caps(speakers=False, word_confidence=False), video=False, diarize=True
    )
    assert by.lost == ("speakers",) and by.capabilities == ("word_times",)


@pytest.mark.parametrize(
    ("artifact", "diarize", "path"),
    [
        (_artifact(_turn("Alice")), True, "turns[0].speaker"),
        (_artifact(_turn("Speaker 0")), True, "turns[0].speaker"),
        (_artifact(_turn(), _turn("Speaker 2")), False, "turns[0].speaker"),
        (_artifact(_turn(speaker_email="ana@example.com")), True, "turns[0].speaker_email"),
        (_artifact(participants=[{"name": "Ana"}]), True, "transcript.participants"),
        (_artifact(title="Weekly sync"), True, "transcript.title"),
        (_artifact(started_at="2026-11-03T14:00:00Z"), True, "transcript.started_at"),
        (_artifact(recording_link="https://example.com/r"), True, "transcript.recording_link"),
        (_artifact(_turn(), _turn("Speaker 2", 50.0, 61.5), total=60), True, "turns[1].end"),
        (_artifact(_turn(), _turn(start=5.0, end=2.0)), True, "turns[1].end"),
        (_artifact(_turn(), _turn(start="3")), True, "turns[1].start"),
        # A blank turn is dropped, and still counted in the index a refusal names.
        (_artifact(_turn(text=" "), _turn("Alice")), True, "turns[1].speaker"),
    ],
)
def test_a_transcript_naming_a_person_or_out_of_form_is_refused_by_path(
    artifact: Artifact, diarize: bool, path: str
) -> None:
    with pytest.raises(media.MediaArtifactInvalid) as e:
        media.checked_transcript(artifact, _caps(), video=False, diarize=diarize)
    assert str(e.value).startswith(f"{path}: ")


def test_a_turn_ending_within_a_second_past_the_length_is_taken() -> None:
    upload, _ = media.checked_transcript(
        _artifact(_turn(), _turn("Speaker 2", 50.0, 61.0), total=60),
        _caps(),
        video=False,
        diarize=True,
    )
    assert upload.turns[-1].end == 61.0


def test_an_artifact_with_no_transcript_is_refused() -> None:
    bare = Artifact("audio", "x", "1", (), Coverage("seconds", 1, 1))
    with pytest.raises(media.MediaArtifactInvalid, match=r"^transcript: "):
        media.checked_transcript(bare, _caps(), video=False, diarize=True)


def _upload(participants: list[dict[str, str]]) -> Any:
    words = [{"text": "hello", "start": 0.0, "confidence": 0.9}]
    low = [{"text": "maybe", "start": 3.0, "confidence": 0.2}]
    return transcript_of(
        {
            "participants": participants,
            "turns": [_turn(words=words), _turn("Speaker 2", 3.0, 4.0, text="maybe", words=low)],
        }
    )


def test_a_media_turn_map_ties_no_label_to_a_participant_of_that_name() -> None:
    upload = _upload([{"name": "Speaker 1", "email": "one@example.com"}, {"name": "Ana"}])
    c = media.media_turn_map(upload, threshold=THRESHOLD)
    assert [t.speaker_ref for t in c.turn_map.turns] == [-1, -1]
    assert [p.name for p in c.turn_map.participants] == ["Speaker 1", "Ana"]
    assert c.turn_map.time_precision == "turn"
    assert [(c.text[a:b], score) for a, b, score, _ in c.turn_map.low_confidence] == [
        ("maybe", 0.2)
    ]


def test_a_media_document_counts_the_decoded_seconds_whole() -> None:
    cov = media.coverage_of(599.2, ["visual"])
    assert (cov.unit, cov.total, cov.extracted, cov.lost) == ("seconds", 600, 600, ("visual",))
    assert not cov.complete
    assert media.coverage_of(60.0, []).complete


def test_a_media_documents_record_keeps_the_transcript_blocks_and_names_its_transcriber() -> None:
    from server.knowledge.domain.transcript_upload import artifact

    c = media.media_turn_map(_upload([]), threshold=THRESHOLD)
    by = media.TranscribedBy("local", "transducer-0.6b-int8", "cpu", ("word_times",), ("visual",))
    cov = media.coverage_of(4.0, by.lost)
    record = media.artifact_of(c, coverage=cov, fmt="video", by=by)
    assert record.blocks == artifact(c).blocks and record.blocks
    assert (record.format, record.parser, record.parser_version, record.coverage) == (
        "video",
        "stt-local",
        "transducer-0.6b-int8/cpu",
        cov,
    )


def _job(**changes: Any) -> media.MediaJob:
    ref = media.MediaSourceRef(
        kind="recording",
        source_id="src-1",
        item_id="item-1",
        file_id="file-1",
        revision="2026-11-03T14:00:00Z",
        size_bytes=1_000_000,
        address="recording://acme/meetings/item-1",
    )
    by = media.TranscribedBy("openai_compatible", "remote-1", "cpu", ("word_times",), ("speakers",))
    fields: dict[str, Any] = {"seconds": 59.5, "transcribed_by": by, "source": ref, "bound": None}
    return media.MediaJob(**(fields | changes))


def test_a_jobs_media_record_round_trips() -> None:
    job = _job()
    assert media.MediaJob.of(job.to_json()) == job
    assert media.MediaJob.of(job.to_json()).source.address == "recording://acme/meetings/item-1"
    upload = media.MediaJob()
    assert media.MediaJob.of(upload.to_json()) == upload
    bounded = media.MediaJob(bound=7_200)
    assert media.MediaJob.of(bounded.to_json()).bound == 7_200


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["transcribed_by"].update(backend="x"),
        lambda d: d["transcribed_by"].update(lost=["pages"]),
        lambda d: d["transcribed_by"].update(capabilities=["visual"]),
        lambda d: d["source"].update(kind="mail"),
        lambda d: d["source"].update(size_bytes=-1),
        lambda d: d.update(seconds=-1),
        lambda d: d.update(bound=1.5),
        lambda d: d["source"].update(address="a" * 5_000),
    ],
)
def test_a_jobs_media_record_out_of_bounds_is_refused(change: Any) -> None:
    d = json.loads(_job().to_json())
    change(d)
    with pytest.raises(ValueError):
        media.MediaJob.of(json.dumps(d))


def test_a_record_over_its_size_is_not_written() -> None:
    long = _job(source=media.MediaSourceRef("table", "s", "i", "", "r", None, "a" * 5_000))
    with pytest.raises(ValueError, match="over 4096 bytes"):
        long.to_json()


_ENDED = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


def _ended(code: str, bound: int | None = None) -> dict[str, Any]:
    return {
        "state": "failed",
        "error_code": code,
        "media": media.MediaJob(bound=bound).to_json() if bound is not None else "",
        "updated_at": _ENDED,
    }


def _resubmits(latest: dict[str, Any], *, full: bool = True, hours: float = 25, **bounds: int):
    limits = {"max_seconds": 7_200, "max_bytes": 1_000} | bounds
    return media.resubmits(latest, full=full, now=_ENDED + timedelta(hours=hours), **limits)


def test_a_job_the_media_failed_or_the_source_refused_is_never_resubmitted() -> None:
    for code in ("corrupt", "no_speech", "format_mismatch", "write_refused"):
        assert not _resubmits(_ended(code), hours=24 * 30)


def test_a_job_past_a_bound_is_resubmitted_once_the_bound_rises() -> None:
    assert not _resubmits(_ended("too_long", 7_200), max_seconds=7_200, hours=24 * 30)
    assert _resubmits(_ended("too_long", 7_200), max_seconds=10_800, full=False, hours=0)
    assert not _resubmits(_ended("too_large", 1_000), max_bytes=1_000, hours=24 * 30)
    assert _resubmits(_ended("too_large", 1_000), max_bytes=2_000, full=False, hours=0)
    # With no bound stored, the daily rule.
    assert _resubmits(_ended("too_long"), hours=25)
    assert not _resubmits(_ended("too_long"), hours=23)


@pytest.mark.parametrize(
    "record", ["{", "[]", '{"bound": -1}', '{"bound": 9, "transcribed_by": {"backend": "x"}}']
)
def test_an_unreadable_media_record_holds_no_bound(record: str) -> None:
    unreadable = _ended("too_large") | {"media": record}
    assert _resubmits(unreadable, max_bytes=10**9, hours=25)
    assert not _resubmits(unreadable, max_bytes=10**9, hours=23)


def test_a_media_record_nested_past_the_parsers_depth_holds_no_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """json.loads raises RecursionError, not ValueError, past its depth, which an
    interpreter with a low C stack limit meets within the record's 4 KiB."""

    def too_deep(raw: str) -> Any:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(media, "json", SimpleNamespace(loads=too_deep, dumps=json.dumps))
    with pytest.raises(ValueError, match="nested too deep"):
        media.MediaJob.of("[[]]")
    assert _resubmits(_ended("too_large") | {"media": "[[]]"}, max_bytes=10**9, hours=25)


@pytest.mark.parametrize("code", ["retries_exhausted", "invalid_artifact", "cancelled"])
def test_any_other_failure_is_resubmitted_at_a_full_listing_a_day_after_it_ended(
    code: str,
) -> None:
    assert not _resubmits(_ended(code), full=False, hours=25)
    assert not _resubmits(_ended(code), full=True, hours=23)
    assert _resubmits(_ended(code), full=True, hours=25)


def test_terminal_codes_are_the_medias_own_and_the_refused_write() -> None:
    assert media.TERMINAL_CODES == {
        "no_speech",
        "corrupt",
        "format_mismatch",
        "secret_refused",
        "write_refused",
    }
    for code in ("no_extractor", "stt_unpriced", "invalid_artifact", "too_long", "too_large"):
        assert code not in media.TERMINAL_CODES
    assert media.BOUND_CODES == {"too_long", "too_large"}
