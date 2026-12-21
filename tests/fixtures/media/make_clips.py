"""Writes the media clips of this directory (README.md). Run by hand, with a speech
synthesis model unpacked at `--voices` and the `transcriber` extra installed:

    python tests/fixtures/media/make_clips.py --voices <dir>

Every clip is synthesized, so none holds a recorded person's voice. The output is
deterministic for one model and one decoder build; the committed files are the ones
the tests and the transcriber's startup check read.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
from fractions import Fraction
from pathlib import Path
from typing import Any

import av
import numpy as np

# The speech library bundles its own ONNX Runtime, which has no usage reporter at the
# locked release. One that has reads this as it loads, and this script imports no
# Loom package that sets it.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"

HERE = Path(__file__).resolve().parent
BUNDLED = HERE.parents[2] / "extractor" / "loom_extractor" / "stt" / "fixtures"
RATE = 24_000
LENGTH_S = 60.0
LEAD_S = 0.5
TURN_GAP_S = 0.7
SENTENCE_GAP_S = 0.3
VOICES = {"Speaker 1": 3, "Speaker 2": 16}
# Public-domain text: the English passage of "The Principles of the International
# Phonetic Association" (1912) and Aesop's "The Ant and the Grasshopper" as Joseph Jacobs
# retold it (1894).
TURNS = [
    ("Speaker 1", ["The North Wind and the Sun were disputing which was the stronger, when a traveller came along wrapped in a warm cloak."]),
    ("Speaker 2", ["They agreed that the one who first succeeded in making the traveller take his cloak off should be considered stronger than the other."]),
    ("Speaker 1", ["Then the North Wind blew as hard as he could, but the more he blew the more closely did the traveller fold his cloak around him."]),
    ("Speaker 2", ["And at last the North Wind gave up the attempt.", "Then the Sun shone out warmly, and immediately the traveller took off his cloak."]),
    ("Speaker 1", ["And so the North Wind was obliged to confess that the Sun was the stronger of the two."]),
    ("Speaker 2", ["An ant passed by, bearing along with great toil an ear of corn he was taking to the nest."]),
    ("Speaker 1", ["Why not come and chat with me, said the grasshopper, instead of toiling and moiling in that way?"]),
    ("Speaker 2", ["I am helping to lay up food for the winter, said the ant, and recommend you to do the same."]),
]


def _synthesizer(voices: Path) -> Any:  # the synthesis package ships no types
    import sherpa_onnx as so

    model = so.OfflineTtsKokoroModelConfig(
        model=str(voices / "model.int8.onnx"),
        voices=str(voices / "voices.bin"),
        tokens=str(voices / "tokens.txt"),
        data_dir=str(voices / "espeak-ng-data"),
        lexicon=str(voices / "lexicon-us-en.txt"),
        lang="en-us",
    )
    return so.OfflineTts(so.OfflineTtsConfig(model=so.OfflineTtsModelConfig(kokoro=model, num_threads=4)))


def _speech_span(samples: np.ndarray) -> tuple[int, int]:
    """The first and last sample above a fiftieth of the peak: the sentence's speech."""
    loud = np.flatnonzero(np.abs(samples) > np.abs(samples).max() / 50)
    return int(loud[0]), int(loud[-1]) + 1


def _word_starts(text: str, start: float, end: float) -> list[tuple[str, float]]:
    """Each word's start, spread over the speech span by the characters before it: a
    word's error is under a few hundred milliseconds, inside the startup check's bound."""
    words = text.split()
    weights = [len(re.sub(r"[^\w']", "", w)) + 1 for w in words]
    total = sum(weights)
    out, before = [], 0
    for w, weight in zip(words, weights, strict=True):
        out.append((w, round(start + (end - start) * before / total, 2)))
        before += weight
    return out


def dialogue(voices: Path) -> tuple[np.ndarray, dict[str, object]]:
    tts = _synthesizer(voices)
    audio = [np.zeros(int(LEAD_S * RATE), np.float32)]
    at = LEAD_S
    turns = []
    for speaker, sentences in TURNS:
        words: list[dict[str, object]] = []
        first = last = 0.0
        for i, sentence in enumerate(sentences):
            made = tts.generate(sentence, sid=VOICES[speaker], speed=1.0)
            assert made.sample_rate == RATE, made.sample_rate
            samples = np.asarray(made.samples, np.float32)
            lo, hi = _speech_span(samples)
            samples = samples[lo:hi]
            begin, finish = at, at + len(samples) / RATE
            words += [{"text": w, "start": s} for w, s in _word_starts(sentence, begin, finish)]
            first = begin if i == 0 else first
            last = finish
            audio.append(samples)
            gap = SENTENCE_GAP_S if i + 1 < len(sentences) else TURN_GAP_S
            audio.append(np.zeros(int(gap * RATE), np.float32))
            at = finish + int(gap * RATE) / RATE
        text = " ".join(sentences)
        turns.append({"speaker": speaker, "start": round(first, 2), "end": round(last, 2), "text": text, "words": words})
    joined = np.concatenate(audio)
    assert len(joined) <= LENGTH_S * RATE, f"the dialogue runs {len(joined) / RATE:.1f} s"
    joined = np.concatenate([joined, np.zeros(int(LENGTH_S * RATE) - len(joined), np.float32)])
    return joined, {"turns": turns}


def music(seconds: float, seed: int = 7) -> np.ndarray:
    """Plucked tones over held chords, at a steady tempo: sound with no speech in it."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(seconds * RATE), np.float32)
    scale = [220.0 * 2 ** (s / 12) for s in (0, 2, 3, 5, 7, 8, 10, 12, 14, 15)]
    beat = int(0.375 * RATE)
    t = np.arange(beat * 2) / RATE
    for at in range(0, len(out) - beat * 2, beat):
        f = scale[rng.integers(len(scale))]
        note = sum(np.sin(2 * math.pi * f * k * t) / k for k in (1, 2, 3)) * np.exp(-4 * t)
        out[at : at + len(note)] += 0.18 * note.astype(np.float32)
    bar = beat * 8
    t = np.arange(bar) / RATE
    for at in range(0, len(out) - bar, bar):
        root = scale[rng.integers(5)] / 2
        chord = sum(np.sin(2 * math.pi * root * r * t) for r in (1, 1.25, 1.5))
        out[at : at + bar] += 0.06 * (chord * np.minimum(1, t * 4) * np.minimum(1, (bar / RATE - t) * 4)).astype(np.float32)
    return out / max(1.0, float(np.abs(out).max()) / 0.9)


def _audio_stream(container: av.container.OutputContainer, codec: str, rate: int, bit_rate: int) -> av.AudioStream:
    stream = container.add_stream(codec, rate=rate)
    stream.cctx.layout = "mono"
    stream.cctx.bit_rate = bit_rate
    return stream


def _encode_audio(container: av.container.OutputContainer, stream: av.AudioStream, samples: np.ndarray) -> None:
    rate = stream.cctx.sample_rate
    resampled = _resample(samples, rate)
    step = 960 if stream.cctx.name == "libopus" else 1024
    for i in range(0, len(resampled), step):
        frame = av.AudioFrame.from_ndarray(resampled[i : i + step].reshape(1, -1), format="flt", layout="mono")
        frame.sample_rate = rate
        frame.pts = i
        frame.time_base = Fraction(1, rate)
        container.mux(stream.encode(frame))
    container.mux(stream.encode(None))


def _resample(samples: np.ndarray, rate: int) -> np.ndarray:
    if rate == RATE:
        return samples
    n = int(round(len(samples) * rate / RATE))
    return np.interp(np.arange(n) * RATE / rate, np.arange(len(samples)), samples).astype(np.float32)


def write_opus(path: Path, samples: np.ndarray, bit_rate: int) -> None:
    with av.open(str(path), "w", format="ogg") as out:
        _encode_audio(out, _audio_stream(out, "libopus", 48_000, bit_rate), samples)


def write_video(path: Path, samples: np.ndarray) -> None:
    """The dialogue as AAC beside a video stream of one frame a second."""
    with av.open(str(path), "w", format="mp4") as out:
        video = out.add_stream("mpeg4", rate=1)
        video.cctx.width, video.cctx.height, video.cctx.pix_fmt = 160, 96, "yuv420p"
        audio = _audio_stream(out, "aac", 24_000, 48_000)
        for i in range(int(LENGTH_S)):
            shade = np.full((96, 160, 3), (i * 37 % 256, i * 59 % 256, i * 83 % 256), np.uint8)
            frame = av.VideoFrame.from_ndarray(shade, format="rgb24")
            frame.pts = i
            out.mux(video.encode(frame))
        out.mux(video.encode(None))
        _encode_audio(out, audio, samples)


def write_truncated(path: Path, samples: np.ndarray) -> None:
    """Twenty seconds of AAC in an MP4 whose index sits at the end, cut before it."""
    with av.open(str(path), "w", format="ipod") as out:
        _encode_audio(out, _audio_stream(out, "aac", 24_000, 32_000), samples[: 20 * RATE])
    data = path.read_bytes()
    path.write_bytes(data[: len(data) * 3 // 5])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--voices", type=Path, required=True)
    args = parser.parse_args()
    speech, reference = dialogue(args.voices)
    # The dialogue ships in the package: the transcriber checks itself on it at start.
    BUNDLED.mkdir(parents=True, exist_ok=True)
    write_opus(BUNDLED / "two_speakers_60s.opus", speech, 24_000)
    (BUNDLED / "two_speakers_60s.json").write_text(json.dumps(reference, indent=2) + "\n")
    write_opus(HERE / "music_10min.opus", music(600.0), 12_000)
    write_video(HERE / "talk_with_frames.mp4", speech)
    write_truncated(HERE / "truncated.m4a", speech)
    (HERE / "mislabelled.wav").write_text("A text file named as a WAV recording.\n" * 8)


if __name__ == "__main__":
    main()
