"""The transcriber's pure steps, with no model and no child: speech regions from
frame probabilities, the hallucination guard, speakers per word, turns, what a
transcript lost, word times from recognizer tokens, the model process's answer read
as untrusted, and an artifact the server's transcript upload form reads."""

from __future__ import annotations

import json
import math
import random

import pytest

from loom_extractor.stt import align, diarize, transcript, vad
from loom_extractor.stt.decode import Probe
from loom_extractor.stt.model import ModelOutput, RawWord, Region, SpeakerSegment
from loom_extractor.stt.options import JobOptions
from loom_extractor.stt.profiles import FormatCaps
from server.knowledge.domain import transcript_upload

FRAME_S = 0.032
CAPS = FormatCaps(
    options=("language", "diarize", "max_media_seconds", "deadline_factor"),
    speakers=True,
    word_times=True,
    word_confidence=True,
    languages=("en",),
    max_media_seconds=7200,
    backend="local",
    model="test-model",
    profile="cpu",
)
AUDIO = Probe("ogg", 60.0, 0, "opus", 0)


def _frames(*spans: tuple[float, float], total_s: float) -> list[float]:
    """One probability a frame: 0.9 inside a span (seconds), 0.1 outside."""
    return [
        0.9 if any(a <= i * FRAME_S < b for a, b in spans) else 0.1
        for i in range(int(total_s / FRAME_S))
    ]


def _word(text: str, start: float, end: float | None = None, **kw: object) -> RawWord:
    fields: dict[str, object] = {"timed": True, "logprob": -0.1} | kw
    return RawWord(text, start, start + 0.3 if end is None else end, **fields)  # type: ignore[arg-type]


def test_a_gap_under_a_second_joins_two_runs_and_each_region_is_padded() -> None:
    probs = _frames((2.0, 4.0), (4.5, 6.0), (9.0, 11.0), total_s=20)
    regions = vad.frames_to_regions(probs, FRAME_S)
    assert len(regions) == 2
    first, second = regions
    assert first.start == pytest.approx(2.0 - vad.PAD_S, abs=FRAME_S)
    assert first.end == pytest.approx(6.0 + vad.PAD_S, abs=FRAME_S)
    assert second.start == pytest.approx(9.0 - vad.PAD_S, abs=FRAME_S)


def test_a_short_blip_is_no_region_and_padding_stops_at_the_recording() -> None:
    probs = _frames((0.0, 3.0), (8.0, 8.1), total_s=10)
    assert vad.frames_to_regions(probs, FRAME_S) == [Region(0.0, pytest.approx(3.2, abs=FRAME_S))]  # type: ignore[arg-type]


def test_a_long_run_is_cut_into_regions_of_at_most_thirty_seconds_at_quiet_frames() -> None:
    probs = _frames((1.0, 76.0), total_s=80)
    for i in (int(28.0 / FRAME_S), int(55.0 / FRAME_S)):
        probs[i] = 0.6  # still speech, the quietest in its window
    regions = vad.frames_to_regions(probs, FRAME_S)
    assert len(regions) >= 3
    assert all(r.end - r.start <= vad.MAX_REGION_S for r in regions)
    # The pieces abut: a cut adds no pad, so no word is heard twice.
    assert all(a.end == b.start for a, b in zip(regions, regions[1:], strict=False))
    assert regions[0].end == pytest.approx(28.0, abs=FRAME_S)


def test_the_guard_drops_a_word_outside_speech_and_keeps_two_of_a_loop() -> None:
    regions = [Region(0.0, 10.0)]
    words = [_word("hello", 1.0), _word("ghost", 12.0)]
    assert transcript.guard(words, regions) == ([words[0]], 1)
    looped = [_word("go", 1.0 + i * 0.3) for i in range(6)]
    kept, dropped = transcript.guard(looped, regions)
    assert [w.text for w in kept] == ["go", "go"] and dropped == 4
    gram = ["thank", "you", "all"]
    loop = [_word(gram[i % 3], 0.1 * i) for i in range(21)] + [_word("end", 3.0)]
    kept, dropped = transcript.guard(loop, regions)
    assert [w.text for w in kept] == [*gram, *gram, "end"] and dropped == 15


def test_a_word_takes_the_speaker_it_overlaps_most_else_the_nearest_else_the_last() -> None:
    found = [SpeakerSegment(0.0, 5.0, 0), SpeakerSegment(5.0, 9.0, 1)]
    words = [_word("a", 1.0), _word("b", 4.9, 5.6), _word("c", 9.5), _word("d", 20.0)]
    assert transcript.assign_speakers(words, found) == [0, 1, 1, 1]
    assert transcript.assign_speakers(words, []) == [None, None, None, None]


def _every_segment(words: list[RawWord], found: list[SpeakerSegment]) -> list[int | None]:
    """`assign_speakers` as its rule reads, each word against every segment."""

    def gap(w: RawWord, s: SpeakerSegment) -> float:
        return max(s.start - w.end, w.start - s.end)

    out: list[int | None] = []
    for w in words:
        overlaps = [(min(w.end, s.end) - max(w.start, s.start), s.cluster) for s in found]
        best = max(overlaps, key=lambda o: o[0], default=(0.0, None))
        who = best[1] if best[0] > 0 else None
        near = min(found, key=lambda s: gap(w, s), default=None)
        if who is None and near is not None and gap(w, near) <= transcript.NEAREST_S:
            who = near.cluster
        out.append(who if who is not None else (out[-1] if out else None))
    return out


def _spans(rng: random.Random, n: int, longest: float) -> list[tuple[float, float]]:
    out = []
    for _ in range(n):
        start = round(rng.uniform(0, 300), 2)
        out.append((start, round(start + rng.choice((0.0, rng.uniform(0, longest))), 2)))
    return out


@pytest.mark.parametrize("seed", range(20))
def test_speakers_and_speech_found_by_bisection_match_every_segment_read(seed: int) -> None:
    rng = random.Random(seed)
    found = sorted(
        (SpeakerSegment(a, b, rng.randrange(4)) for a, b in _spans(rng, 60, 20.0)),
        key=lambda s: (s.start, s.end),
    )
    words = [_word(f"w{i}", a, b) for i, (a, b) in enumerate(sorted(_spans(rng, 300, 1.0)))]
    assert transcript.assign_speakers(words, found) == _every_segment(words, found)
    regions = [Region(a, b) for a, b in _spans(rng, 40, 8.0)]
    voiced = [w for w in words if any(r.start - 0.2 <= w.start <= r.end + 0.2 for r in regions)]
    assert transcript.guard(words, regions) == (voiced, len(words) - len(voiced))


def test_speakers_are_labelled_by_first_appearance_and_a_brief_cluster_is_merged() -> None:
    found = [
        SpeakerSegment(0.0, 10.0, 7),
        SpeakerSegment(10.0, 12.0, 3),  # 2 s in all: under the 8 s a speaker needs
        SpeakerSegment(12.0, 30.0, 5),
        SpeakerSegment(30.0, 40.0, 7),
    ]
    relabelled = diarize.relabel(found)
    assert [s.cluster for s in relabelled] == [0, 0, 1, 0]
    # None long enough: all go to the longest.
    brief = [SpeakerSegment(0.0, 2.0, 4), SpeakerSegment(2.0, 5.0, 9)]
    assert {s.cluster for s in diarize.relabel(brief)} == {0}
    words = [_word("x", 1.0), _word("y", 15.0), _word("z", 31.0)]
    spoken = transcript.turns(words, transcript.assign_speakers(words, relabelled), diarize=True)
    assert [t["speaker"] for t in spoken] == ["Speaker 1", "Speaker 2", "Speaker 1"]


def _cluster_gap(a: list[SpeakerSegment], b: list[SpeakerSegment]) -> float:
    return min(max(x.start - y.end, y.start - x.end, 0.0) for x in a for y in b)


@pytest.mark.parametrize("seed", range(20))
def test_a_brief_cluster_merges_into_a_kept_one_as_near_as_every_pair_read_finds(
    seed: int,
) -> None:
    rng = random.Random(seed)
    found = [SpeakerSegment(a, b, rng.randrange(10)) for a, b in _spans(rng, 80, 4.0)]
    by_cluster: dict[int, list[SpeakerSegment]] = {}
    for s in found:
        by_cluster.setdefault(s.cluster, []).append(s)
    kept = [c for c, segs in by_cluster.items() if sum(s.end - s.start for s in segs) >= 8.0]
    assert kept and len(kept) < len(by_cluster)
    label: dict[int, int] = {}
    ordered = sorted(found, key=lambda s: (s.start, s.end))
    for s, r in zip(ordered, diarize.relabel(found), strict=True):
        assert label.setdefault(s.cluster, r.cluster) == r.cluster  # one label a cluster
    owner = {label[k]: k for k in kept}
    assert len(owner) == len(kept)  # a label of its own for each kept cluster
    for c, segs in by_cluster.items():
        if c not in kept:
            nearest = min(_cluster_gap(segs, by_cluster[k]) for k in kept)
            assert _cluster_gap(segs, by_cluster[owner[label[c]]]) == nearest


def test_a_turn_ends_at_a_gap_at_sixty_seconds_and_at_its_word_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gap = [_word("a", 0.0), _word("b", 0.4), _word("c", 2.0)]
    assert [len(t["words"]) for t in transcript.turns(gap, [0] * 3, diarize=True)] == [2, 1]
    steady = [_word("w", i * 0.5, i * 0.5 + 0.4) for i in range(200)]  # 100 s, no gap
    long_turns = transcript.turns(steady, [0] * 200, diarize=True)
    assert all(t["end"] - t["start"] <= transcript.TURN_MAX_S for t in long_turns)
    assert len(long_turns) == 2
    monkeypatch.setattr(transcript, "MAX_WORDS_PER_TURN", 50)
    assert [len(t["words"]) for t in transcript.turns(steady, [0] * 200, diarize=True)] == [50] * 4
    plain = transcript.turns(gap, [None] * 3, diarize=False)
    assert {t["speaker"] for t in plain} == {""}


def test_confidence_is_the_probability_of_the_mean_log_probability() -> None:
    assert transcript.confidence(_word("yes", 0.0, logprob=-0.5)) == pytest.approx(math.exp(-0.5))
    assert transcript.confidence(_word("—", 0.0, logprob=-0.5)) is None
    assert transcript.confidence(_word("yes", 0.0, logprob=None)) is None
    (turn,) = transcript.turns(
        [_word("a", 0.0, logprob=-0.2), _word("b", 0.4, logprob=-0.4)], [0, 0], diarize=True
    )
    assert turn["confidence"] == round((math.exp(-0.2) + math.exp(-0.4)) / 2, 3)


def test_what_a_transcript_lost_is_named() -> None:
    words = [_word("a", 0.0)]
    kw = {"diarize": True, "speakers": 2, "words": words}
    assert transcript.lost_of("audio", AUDIO, CAPS, **kw) == ()  # type: ignore[arg-type]
    assert transcript.lost_of("video", AUDIO, CAPS, **kw) == ("visual",)  # type: ignore[arg-type]
    assert transcript.lost_of("audio", AUDIO, CAPS, **(kw | {"diarize": False})) == ("speakers",)  # type: ignore[arg-type]
    assert transcript.lost_of("audio", AUDIO, CAPS, **(kw | {"speakers": 1})) == ("speakers",)  # type: ignore[arg-type]
    untimed = [_word("a", 0.0, timed=False, logprob=None)]
    assert transcript.lost_of("audio", AUDIO, CAPS, **(kw | {"words": untimed})) == (  # type: ignore[arg-type]
        "word_times",
        "word_confidence",
    )


def test_tokens_join_into_words_timed_in_the_recording() -> None:
    region = Region(10.0, 14.0)
    tokens = [" The", " nor", "th", " wind", "."]
    times = [0.1, 0.5, 0.7, 1.2, 3.9]
    words = align.words_of(tokens, times, [-0.1, -0.2, -0.4, -0.1, -0.3], region)
    assert [w.text for w in words] == ["The", "north", "wind."]
    assert [w.start for w in words] == [10.1, 10.5, 11.2]
    # A word ends at the next one's start, its last token plus the cap, or the region.
    assert [w.end for w in words] == [10.5, 11.2, 14.0]
    assert words[1].logprob == pytest.approx(-0.3)
    assert align.words_of(tokens, times, None, region)[0].logprob is None


def test_the_model_process_answer_is_read_within_its_bounds() -> None:
    good = {
        "speech_seconds": 5.0,
        "regions": [{"start": 0.0, "end": 5.0}],
        "speakers": [{"start": 0.0, "end": 5.0, "cluster": 0}],
        "words": [{"text": "hi", "start": 0.1, "end": 0.4, "timed": True, "logprob": -0.1}],
    }
    out = ModelOutput.of(json.dumps(good).encode(), seconds=10)
    assert out.words[0] == RawWord("hi", 0.1, 0.4, True, -0.1)
    assert ModelOutput.of(out.to_json(), seconds=10) == out
    word = good["words"][0]  # type: ignore[index]
    for bad in (
        good | {"words": [word | {"start": 30.0, "end": 31.0}]},  # past the media
        good | {"words": [word | {"end": 0.0}]},  # ends before it starts
        good | {"words": [word | {"text": "x" * 201}]},
        good | {"words": [word | {"logprob": 0.5}]},
        good | {"words": [word | {"timed": 1}]},
        good | {"speech_seconds": math.nan},
        good | {"regions": "all"},
    ):
        with pytest.raises(ValueError):
            ModelOutput.of(json.dumps(bad).encode(), seconds=10)


def _artifact() -> dict[str, object]:
    words = [_word("Hello", 0.5), _word("there.", 0.9), _word("Hi", 3.0, timed=False)]
    spoken = transcript.turns(words, [0, 0, 1], diarize=True)
    return transcript.artifact(
        "audio",
        spoken,
        seconds=59.2,
        speech_seconds=3.5,
        lost=("word_times",),
        caps=CAPS,
        opts=JobOptions("auto", True, 7200, 1.0),
        dropped=0,
        speakers=2,
    ).to_dict()


def test_the_artifact_holds_turns_the_server_upload_form_reads() -> None:
    doc = _artifact()
    assert doc["blocks"] == []
    coverage = doc["coverage"]
    assert isinstance(coverage, dict)
    assert (coverage["unit"], coverage["total"], coverage["extracted"]) == ("seconds", 60, 60)
    assert (coverage["lost"], coverage["complete"]) == (["word_times"], False)
    assert doc["parser_version"] == "1+cpu+local+test-model"
    upload = transcript_upload.parse_transcript_json(json.dumps(doc["transcript"]).encode())
    assert [t.speaker for t in upload.turns] == ["Speaker 1", "Speaker 2"]
    assert [w.start for w in upload.turns[0].words] == [0.5, 0.9]
    assert upload.turns[1].words[0].start is None


def test_the_transcript_bounds_are_the_upload_forms() -> None:
    assert transcript.MAX_TURNS == transcript_upload.MAX_TURNS
    assert transcript.MAX_WORDS_PER_TURN == transcript_upload.MAX_WORDS_PER_TURN
