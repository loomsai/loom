"""The transcriber's qualification harness (bench/transcriber.py) without a model run:
its scorers against hand cases and brute force, its rows over transcripts given as
the transcriber's answers, the record it writes, and the held-out set it refuses."""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import random
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bench import transcriber as harness
from bench._gate import verdict_for
from bench.bootstrap import BootResult
from loom_extractor.service import Config, Refused
from loom_extractor.stt import qualify, scoring
from loom_extractor.stt.config import SttConfig
from server.knowledge.domain.transcript_upload import TranscriptUpload, parse_transcript_json

Seg, Word = scoring.Segment, scoring.Word


@pytest.mark.parametrize(
    ("ref", "hyp", "errors"),
    [
        ("the cat sat", "the cat sat", 0),
        ("the cat sat", "the dog sat", 1),  # a substitution
        ("the cat sat", "the cat sat down", 1),  # an insertion
        ("the cat sat", "cat sat", 1),  # a deletion
        ("the cat sat", "", 3),
        ("", "the cat", 2),
        ("a b c d e", "b a c e d f", 4),
    ],
)
def test_word_edits_count_substitutions_insertions_and_deletions(
    ref: str, hyp: str, errors: int
) -> None:
    assert scoring.edits(ref.split(), hyp.split()) == errors


def test_word_edits_equal_the_full_edit_table() -> None:
    rng = random.Random(3)
    for _ in range(300):
        ref = rng.choices("abcd", k=rng.randrange(0, 12))
        hyp = rng.choices("abcde", k=rng.randrange(0, 12))
        assert scoring.edits(ref, hyp) == scoring._table(ref, hyp)[-1][-1]


def test_word_errors_are_edits_over_the_reference_s_words() -> None:
    assert scoring.word_errors("a b c d".split(), "a x c".split()) == 0.5
    assert (scoring.word_errors([], []), scoring.word_errors([], ["a"])) == (0.0, 1.0)


def test_speaker_attributed_errors_pair_speakers_for_the_fewest_errors() -> None:
    ref = {"Ana": "we ship on friday".split(), "Bo": "after the review".split()}
    swapped = {"Speaker 1": ref["Bo"], "Speaker 2": ref["Ana"]}
    assert scoring.cp_word_errors(ref, swapped) == 0
    one = {"": "we ship on friday after review".split()}
    assert scoring.cp_word_errors({"Ana": ref["Ana"] + ref["Bo"]}, one) == scoring.edits(
        ref["Ana"] + ref["Bo"], one[""]
    )
    # One hypothesis speaker for two: Ana's pairing inserts "after review", and Bo,
    # paired with no one, misses each of his three words.
    assert scoring.cp_word_errors(ref, one) == 2 + 3


def test_the_assignment_has_the_least_total_cost() -> None:
    rng = random.Random(11)
    for _ in range(200):
        cost = [[rng.randrange(-20, 50) for _ in range(6)] for _ in range(6)]
        pairing = scoring.assignment(cost)
        assert sorted(pairing) == list(range(6))
        best = min(
            sum(cost[i][j] for i, j in enumerate(p)) for p in itertools.permutations(range(6))
        )
        assert sum(cost[i][j] for i, j in enumerate(pairing)) == best
    assert scoring.assignment([]) == []
    with pytest.raises(ValueError, match="square"):
        scoring.assignment([[1, 2]])


def test_speaker_error_is_none_for_a_relabelled_hypothesis_and_exact_on_a_confused_second() -> None:
    ref = [Seg("Ana", 0, 4), Seg("Bo", 4, 7), Seg("Ana", 7, 10)]
    relabelled = [Seg("Speaker 2", 0, 4), Seg("Speaker 1", 4, 7), Seg("Speaker 2", 7, 10)]
    assert scoring.speaker_error(ref, relabelled, 10.0) == pytest.approx((0.0, 10.0))
    confused = [Seg("Speaker 2", 0, 3), Seg("Speaker 1", 3, 7), Seg("Speaker 2", 7, 10)]
    assert scoring.speaker_error(ref, confused, 10.0) == pytest.approx((1.0, 10.0))
    # A missed second and a second of false alarm, beside speech two speakers share.
    overlapped = [Seg("Ana", 0, 6), Seg("Bo", 5, 6)]
    hyp = [Seg("x", 1, 6), Seg("y", 5, 7)]
    assert scoring.speaker_error(overlapped, hyp, 8.0) == pytest.approx((2.0, 7.0))
    assert scoring.speaker_error(ref, [], 10.0) == pytest.approx((10.0, 10.0))


def test_word_times_match_by_text_in_order_within_two_seconds() -> None:
    ref = [Word("We", 1.0), Word("ship", 1.4), Word("on", 1.8), Word("Friday.", 2.2)]
    hyp = [
        Word("we", 1.3),
        Word("ship", 4.0),  # its text, but 2.6 s off: unmatched
        Word("on", 1.9),
        Word("friday", None),  # untimed: unmatched
        Word("friday", 2.0),
    ]
    errors, timed = scoring.word_time_errors(ref, hyp)
    assert errors == pytest.approx([0.3, 0.1, 0.2])
    assert timed == 4
    # Each word matches once and in order: a repeated word pairs with its own instance.
    twice = [Word("yes", 0.0), Word("yes", 1.0)]
    assert scoring.word_time_errors(twice, [Word("yes", 1.1)]) == (pytest.approx([0.1]), 2)
    assert scoring.word_time_errors([Word("a", None)], twice) == ([], 0)


def _measure(lb: float, ub: float) -> qualify.Measure:
    return qualify.Measure(
        "audio", "clean long-form", "word accuracy", (lb + ub) / 2, lb, ub, 8, 8, "", None, "pass"
    )


def test_a_row_s_verdict_is_the_paired_gate_s_on_its_interval() -> None:
    grid = [i / 20 for i in range(21)]
    for lb, ub, floor in itertools.product(grid, grid, (0.5, 0.75, 0.85, 0.9)):
        if lb <= ub:
            ours = qualify.row_verdict(_measure(lb, ub), floor)[0]
            assert ours == verdict_for((lb + ub) / 2, lb, ub, band_pp=1.0, min_delta_pp=floor)[0]


def test_a_row_of_a_floor_of_one_is_an_exact_check_and_a_short_row_is_withheld() -> None:
    m = _measure(1.0, 1.0)
    assert qualify.row_verdict(m, 1.0)[0] == "pass"
    assert qualify.row_verdict(_measure(0.99, 0.99), 1.0)[0] == "fail"
    assert qualify.row_verdict(None, 0.85) == ("withheld", "no measure")
    # Recomputed from the row, whatever the record says of it.
    assert qualify.row_verdict(replace(m, n=7), 0.85) == ("withheld", "7 recordings, under 8")
    loose = qualify.row_verdict(replace(m, matched_share=0.6), 0.85)
    assert loose == ("withheld", "0.60 of the reference words matched, under 0.7")
    assert qualify.row_verdict(replace(m, withheld="the run says so"), 0.85)[0] == "withheld"


def _transcript(
    turns: list[tuple[str, float, float, str]], *, timed: bool = True
) -> dict[str, Any]:
    """The upload form of (speaker, start, end, text) turns, each word timed evenly."""
    out = []
    for speaker, start, end, text in turns:
        said = text.split()
        step = (end - start) / len(said)
        words = [
            {"text": w, "start": start + i * step if timed else None} for i, w in enumerate(said)
        ]
        out.append({"speaker": speaker, "start": start, "end": end, "text": text, "words": words})
    return {"turns": out}


_DIALOGUE = [
    ("Ana", 0.0, 120.0, "the plan is to ship the importer on friday after review"),
    ("Bo", 120.0, 240.0, "then the docs need a section on retries and limits"),
    ("Cy", 240.0, 400.0, "and the dashboard shows the new state beside each source"),
]


def _upload(doc: dict[str, Any]) -> TranscriptUpload:
    return parse_transcript_json(json.dumps(doc).encode())


def _held_out(tmp_path: Path, n: int, *, video: int = 0) -> Path:
    lines = []
    for i in range(n + video):
        fmt = "video" if i >= n else "audio"
        (tmp_path / f"r{i}.bin").write_bytes(f"recording {i}".encode())
        slices = sorted(harness.NAMED[fmt])
        lines.append(
            {
                "file": f"r{i}.bin",
                "format": fmt,
                "slices": slices,
                "reference": _transcript(_DIALOGUE),
            }
        )
    (tmp_path / "manifest.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    return tmp_path


def _done(seconds: float, doc: dict[str, Any], lost: frozenset[str]) -> harness.Done:
    return harness.Done(seconds, seconds / 4, _upload(doc), lost)


def _answered(recordings: list[harness.Recording]) -> list[harness.Done | None]:
    """Each recording answered with its reference, relabelled, a video's pictures lost."""
    labels = {"Ana": "Speaker 1", "Bo": "Speaker 2", "Cy": "Speaker 3"}
    turns = [(labels[s], a, b, t) for s, a, b, t in _DIALOGUE]
    return [
        _done(400.0, _transcript(turns), frozenset({"visual"} if r.format == "video" else ()))
        for r in recordings
    ]


def test_a_transcript_equal_to_its_reference_passes_every_row(tmp_path: Path) -> None:
    manifest, recordings = harness.read_held_out(_held_out(tmp_path, 8, video=8))
    rows = {m.key: m for m in harness.measures(recordings, _answered(recordings))}
    assert set(rows) == set(qualify.FLOORS)
    for key, m in rows.items():
        assert (m.value, m.n, m.withheld, m.verdict) == (1.0, 8, "", "pass"), key
    assert rows[qualify.WORD_TIMES].matched_share == 1.0


def test_a_lost_capability_the_artifact_does_not_name_fails_announced_loss(tmp_path: Path) -> None:
    _, recordings = harness.read_held_out(_held_out(tmp_path, 8, video=8))
    outcomes = [
        _done(400.0, _transcript([("", a, b, t) for _, a, b, t in _DIALOGUE]), frozenset())
        for _ in recordings
    ]
    rows = {m.key: m for m in harness.measures(recordings, outcomes)}
    # One speaker label on a three-speaker reference, and video pictures, never named.
    assert rows[("audio", "every slice", "announced loss")].value == 0.0
    assert rows[("video", "held-out video", "announced loss")].verdict == "fail"
    assert rows[("audio", "with speakers", "speaker accuracy")].verdict == "fail"


def test_a_row_s_interval_holds_its_value_when_the_percentiles_miss_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missed(*args: object, **kwargs: object) -> BootResult:
        return BootResult(8, 8, 0.1, math.nextafter(0.1, 1), 0.2, 0, 8, 0, 10_000)

    monkeypatch.setattr(harness, "paired_ratio_bootstrap", missed)
    m = harness.measure(("audio", "clean long-form", "word accuracy"), [harness.Tally(1, 10)] * 8)
    assert (m.lb, m.value, m.ub) == (0.1, 0.1, 0.2)


def test_rows_on_too_few_recordings_are_withheld(tmp_path: Path) -> None:
    _, recordings = harness.read_held_out(_held_out(tmp_path, 7))
    rows = {m.key: m for m in harness.measures(recordings, _answered(recordings))}
    m = rows[("audio", "clean long-form", "word accuracy")]
    assert (m.withheld, m.verdict) == ("7 recordings, under 8", "withheld")
    assert rows[("video", "held-out video", "word accuracy")].n == 0


# Every key a record holds, at any depth: anything else could carry a date, a host or a path.
_KEYS = {
    "record_version", "profile", "backend", "model", "pins_sha256", "parser_version",
    "held_out", "sha256", "file_sha256s", "files", "seconds", "slices",
    "regression_sha256", "measures", "format", "slice", "metric", "value", "lb", "ub",
    "n", "clusters", "withheld", "matched_share", "verdict", "rtf", "arch",
    "logical_cores", "threads", "failed",
}  # fmt: skip


def _keys(doc: Any, slices: bool = False) -> set[str]:
    if isinstance(doc, list):
        return set().union(*(_keys(x) for x in doc))
    if not isinstance(doc, dict) or slices:
        return set()
    return set(doc).union(*(_keys(v, k == "slices") for k, v in doc.items()))


def test_the_record_holds_only_its_named_keys_and_no_date_host_or_path(tmp_path: Path) -> None:
    manifest, recordings = harness.read_held_out(_held_out(tmp_path, 8, video=8))
    outcomes = _answered(recordings)
    outcomes[3] = None
    stt = SttConfig(models_dir=tmp_path / "models", work_dir=tmp_path / "work")
    record = harness.make_record(stt, manifest, recordings, outcomes)
    raw = record.to_json()
    assert qualify.Record.of(raw) == record
    doc = json.loads(raw)
    assert _keys(doc) == _KEYS
    assert set(doc["held_out"]["slices"]) == {s for _, s, _ in qualify.FLOORS}
    assert (record.failed, record.held_out.files) == (1, 16)
    assert record.rtf.value == 0.25
    assert record.held_out.file_sha256s == tuple(sorted(r.sha256 for r in recordings))
    text = raw.decode()
    for leak in (str(tmp_path), "r1.bin", "Ana", "importer"):
        assert leak not in text


def test_a_failed_recording_is_counted_and_its_refusal_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, recordings = harness.read_held_out(_held_out(tmp_path, 1))

    async def refused(*args: object) -> harness.Done:
        raise Refused("too_long", "the media is 11000 s, over 10800 s")

    monkeypatch.setattr(harness, "_transcribe", refused)
    config = Config(token="-" * 16, stt=SttConfig())
    assert asyncio.run(harness.transcribe_all(config, recordings)) == [None]
    shown = "manifest line 1: failed, too_long: the media is 11000 s, over 10800 s"
    assert shown in capsys.readouterr().out


def test_the_latest_turn_decides_speech_past_300_s_whatever_the_file_order(
    tmp_path: Path,
) -> None:
    (tmp_path / "r0.bin").write_bytes(b"recording")
    line = {
        "file": "r0.bin",
        "format": "audio",
        "slices": ["over 300 s with word times"],
        "reference": _transcript([_DIALOGUE[2], *_DIALOGUE[:2]]),  # the latest turn first
    }
    (tmp_path / "manifest.jsonl").write_text(json.dumps(line) + "\n")
    _, (recording,) = harness.read_held_out(tmp_path)
    assert "over 300 s with word times" in recording.slices


def test_the_harness_refuses_a_held_out_file_equal_to_a_committed_fixture(tmp_path: Path) -> None:
    held = _held_out(tmp_path, 2)
    shutil.copyfile(harness.FIXTURES[1] / "two_speakers_60s.opus", held / "r1.bin")
    with pytest.raises(SystemExit, match="manifest line 2: the file is a committed media fixture"):
        harness.read_held_out(held)


_DROPPED = object()  # a key the line leaves out


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"reference": _DROPPED}, "an object with file, format, slices and reference"),
        ({"file": "../r0.bin"}, "file must name a file inside the held-out directory"),
        ({"format": "text"}, "format must be one of audio, video"),
        ({"format": "video", "slices": ["with speakers"]}, "slices must be a list of: none"),
        ({"slices": ["every slice"]}, "slices must be a list of: clean long-form"),
        ({"reference": {"turns": [{"speaker": "", "start": 1}]}}, r"reference: turns\[0\].end"),
        (
            {"slices": ["three or more speakers"], "reference": _transcript(_DIALOGUE[:2])},
            "a reference in 'three or more speakers' needs three or more speakers",
        ),
        (
            {"slices": ["over 300 s with word times"], "reference": _transcript(_DIALOGUE[:2])},
            "a reference in 'over 300 s with word times' needs a start on every word",
        ),
        (
            {
                "slices": ["over 300 s with word times"],
                "reference": _transcript(_DIALOGUE, timed=False),
            },
            "a reference in 'over 300 s with word times' needs a start on every word",
        ),
    ],
)
def test_the_harness_refuses_a_manifest_line_it_cannot_score(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    (tmp_path / "r0.bin").write_bytes(b"recording")
    line = {"file": "r0.bin", "format": "audio", "slices": [], "reference": _transcript(_DIALOGUE)}
    doc = {k: v for k, v in (line | change).items() if v is not _DROPPED}
    (tmp_path / "manifest.jsonl").write_text(json.dumps(doc) + "\n")
    with pytest.raises(SystemExit, match=f"manifest line 1: {message}"):
        harness.read_held_out(tmp_path)


def test_a_remote_run_writes_its_record_apart_and_needs_the_endpoint_s_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote = ["--held-out", str(tmp_path), "--backend", "openai_compatible"]
    with pytest.raises(SystemExit):
        harness.main(remote)
    assert "needs --out: the image holds no endpoint's record" in capsys.readouterr().err
    for name in ("URL", "MODEL", "TOKEN_FILE", "CA_FILE", "LANGUAGES"):
        monkeypatch.delenv(f"LOOM_EXTRACTOR_STT_REMOTE_{name}", raising=False)
    with pytest.raises(SystemExit, match="LOOM_EXTRACTOR_STT_REMOTE_URL must be an https URL"):
        harness.main([*remote, "--out", str(tmp_path / "remote.json")])
    monkeypatch.setenv("LOOM_EXTRACTOR_STT_REMOTE_URL", "https://stt.example.com/v1")
    with pytest.raises(SystemExit, match="REMOTE_URL is set but LOOM_EXTRACTOR_STT_BACKEND is"):
        harness.main(["--held-out", str(tmp_path)])
