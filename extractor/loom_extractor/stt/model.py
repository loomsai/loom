"""The model process of one transcription: `python -P -m loom_extractor.stt.model
<limits JSON>`, with a read-only descriptor of the job's PCM (mono 16 kHz s16le)
inherited at `limits["fd"]` and the request (`ModelRequest`) as JSON on stdin. It
writes `ModelOutput` as JSON to stdout and exits 0.

Before it reads stdin it arranges to die with the service and confines itself as a
decode child does (no socket, no new privilege, Landlock reads of what Python loads it
from and the models directory), and may start threads but no process, under its own
address-space and CPU limits.
It works on PCM alone: voice activity regions, whole-file speaker clustering, then
recognition with word times. The diarizer is freed before the recognizer loads, so
the peak is the larger of the two plus the PCM. In `regions` mode (the openai_compatible
backend, where the service has each region recognized remotely) it stops before the
recognizer loads.

The parent reads the output as untrusted input (`ModelOutput.of`).
"""

from __future__ import annotations

import gc
import json
import math
import sys
from dataclasses import asdict, dataclass
from typing import Any, Literal

from loom_extractor import child

MIN_SPEECH_S = 1.0  # less speech than this is no speech: nothing is recognized
# ModelOutput.of's bounds on what a model process may answer.
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_WORDS = 200_000
MAX_REGIONS = 20_000
MAX_WORD_CHARS = 200


@dataclass(frozen=True)
class ModelRequest:
    mode: Literal["transcribe", "regions"]  # regions: voice activity and speakers alone
    profile: str
    models_dir: str
    threads: int
    diarize: bool
    seconds: float  # the decoded length


@dataclass(frozen=True)
class Region:
    start: float
    end: float


@dataclass(frozen=True)
class SpeakerSegment:
    start: float
    end: float
    cluster: int


@dataclass(frozen=True)
class RawWord:
    text: str
    start: float
    end: float
    timed: bool  # False: the recognizer gave no time; start and end are its region's
    logprob: float | None  # the mean of its tokens' log-probabilities


def _number(value: object, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("a number is required")
    if not low <= value <= high:  # also refuses nan
        raise ValueError(f"{value} is outside {low} to {high}")
    return float(value)


def _items(doc: dict[str, Any], key: str, limit: int) -> list[Any]:
    items = doc.get(key)
    if not isinstance(items, list) or len(items) > limit:
        raise ValueError(f"{key}: a list of at most {limit} items is required")
    return items


@dataclass(frozen=True)
class ModelOutput:
    speech_seconds: float
    regions: tuple[Region, ...]
    speakers: tuple[SpeakerSegment, ...]
    words: tuple[RawWord, ...]

    def to_json(self) -> bytes:
        return json.dumps(asdict(self), separators=(",", ":")).encode()

    @staticmethod
    def of(raw: bytes, *, seconds: float) -> ModelOutput:
        """A model process's answer, read within its bounds: every time in
        [0, seconds + 1] and each word's text at most MAX_WORD_CHARS; ValueError else."""
        if len(raw) > MAX_OUTPUT_BYTES:
            raise ValueError("the model output is over its bound")
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            raise ValueError("the model output is not an object")
        top = seconds + 1

        def span(item: object) -> tuple[float, float]:
            if not isinstance(item, dict):
                raise ValueError("an object is required")
            start, end = _number(item.get("start"), 0, top), _number(item.get("end"), 0, top)
            if end < start:
                raise ValueError("an end is before its start")
            return start, end

        regions = tuple(Region(*span(r)) for r in _items(doc, "regions", MAX_REGIONS))
        speakers = tuple(
            SpeakerSegment(*span(s), int(_number(s.get("cluster"), 0, MAX_REGIONS)))
            for s in _items(doc, "speakers", MAX_REGIONS)
        )
        words = []
        for w in _items(doc, "words", MAX_WORDS):
            start, end = span(w)
            text, timed, logprob = w.get("text"), w.get("timed"), w.get("logprob")
            if not isinstance(text, str) or not 0 < len(text) <= MAX_WORD_CHARS:
                raise ValueError("a word's text is not text of its bound")
            if not isinstance(timed, bool):
                raise ValueError("a word's timed is not a boolean")
            lp = None if logprob is None else _number(logprob, -math.inf, 0)
            words.append(RawWord(text, start, end, timed, lp))
        speech = _number(doc.get("speech_seconds"), 0, top)
        return ModelOutput(speech, regions, speakers, tuple(words))


def run(request: ModelRequest, fd: int) -> ModelOutput:
    """Regions, speakers and, unless in `regions` mode, words of the PCM at `fd`."""
    import mmap

    import numpy as np

    from loom_extractor.stt import align, diarize, vad
    from loom_extractor.stt.profiles import PROFILES

    with mmap.mmap(fd, 0, prot=mmap.PROT_READ) as pcm:
        samples = np.frombuffer(pcm, dtype=np.int16)
        audio = samples.astype(np.float32)
        del samples  # the map closes only once nothing views it
    audio *= 1 / 32768  # in place: a second copy of the recording would count against RLIMIT_AS
    regions = vad.speech_regions(audio, request.models_dir)
    speech = sum(r.end - r.start for r in regions)
    if speech < MIN_SPEECH_S:
        return ModelOutput(speech, tuple(regions), (), ())
    speakers: list[SpeakerSegment] = []
    if request.diarize:
        threads = PROFILES[request.profile].diarizer_threads
        speakers = diarize.segments(audio, request.models_dir, threads)
        gc.collect()  # the diarizer's sessions go before the recognizer's load
    if request.mode == "regions":
        return ModelOutput(speech, tuple(regions), tuple(speakers), ())
    words = align.recognize(audio, regions, request.models_dir, request.threads)
    return ModelOutput(speech, tuple(regions), tuple(speakers), tuple(words))


def _resource_fault(e: BaseException) -> bool:
    """A failed allocation: Python's own, or the runtime's at the address-space limit."""
    return isinstance(e, MemoryError) or "bad_alloc" in str(e)


def main(argv: list[str]) -> int:
    limits = json.loads(argv[1])
    child.die_with_parent(limits["parent"])
    child.confine(
        limits["private_dir"], landlock=True, reads=(limits["models_dir"],), threads_only=True
    )
    child.limit(limits["memory_bytes"], limits["cpu_s"], nproc=False)
    request = ModelRequest(**json.loads(sys.stdin.buffer.read()))
    try:
        out = run(request, limits["fd"])
    except Exception as e:  # noqa: BLE001 — the parent maps the exit; nothing reaches its logs
        return child.EXIT_RESOURCE_LIMIT if _resource_fault(e) else 1
    sys.stdout.buffer.write(out.to_json())
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except MemoryError:
        sys.exit(child.EXIT_RESOURCE_LIMIT)
