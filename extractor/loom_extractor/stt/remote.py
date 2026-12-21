"""The openai_compatible backend: each speech region of a job, as WAV of at most 30 s,
posted to the one transcription endpoint the settings name (`SttConfig.remote_url`),
and the words of its answer rebased to the recording's time.

Only this process makes a connection, and only to that endpoint: https, no redirect
followed, no proxy or certificate setting taken from the environment, the bearer token
read from its file at each job. Voice activity and speaker clustering stay in the model
process, so the endpoint receives speech regions and nothing else. An answer is read as
untrusted input within its bounds, and no answer's body is logged or quoted.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import os
import ssl
import struct
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

from loom_extractor.stt.config import SttConfig, read_token
from loom_extractor.stt.decode import SAMPLE_RATE
from loom_extractor.stt.model import MAX_WORD_CHARS, MAX_WORDS, RawWord, Region
from loom_extractor.stt.pipeline import RemoteUnavailable
from loom_extractor.stt.vad import MAX_REGION_S, MIN_REGION_S

RESPONSE_MAX_BYTES = 1024 * 1024
TEXT_MAX_CHARS = 20_000
WORDS_MAX = 5_000  # words, and segments, in one answer
BACKOFF_S = (1.0, 4.0)  # before the second and the third attempt, the last
RETRY_AFTER_MAX_S = 30.0
CONCURRENCY = 4  # regions in flight per job
REQUEST_TIMEOUT_S = 120.0
# An endpoint a policy drops fails each attempt in this, not in REQUEST_TIMEOUT_S.
CONNECT_TIMEOUT_S = 10.0
# None: the network. Tests put an endpoint in process here.
transport: httpx.AsyncBaseTransport | None = None
sleep = asyncio.sleep  # the wait between attempts; tests put one here that waits none
Form = dict[str, str | list[str]]  # a request's fields beside its file


@dataclass(frozen=True)
class RemoteAnswer:
    words: tuple[tuple[str, float, float], ...]  # text, start, end from the region's start
    timed: bool  # False: the answer timed no word, and each word spans its segment


def pieces(regions: Sequence[Region]) -> list[Region]:
    """The regions in order, each longer than the voice activity step's MAX_REGION_S cut
    into pieces of at most that: the model process's answer is not trusted to hold it.
    A piece under that step's MIN_REGION_S is dropped: it holds less speech than the step
    keeps (a cut can leave a sliver of trailing pad alone), and an endpoint may refuse it."""
    out: list[Region] = []
    for r in regions:
        start = r.start
        while r.end - start > MAX_REGION_S:
            out.append(Region(start, start + MAX_REGION_S))
            start += MAX_REGION_S
        if r.end - start >= MIN_REGION_S:
            out.append(Region(start, r.end))
    return out


def wav_of(samples: bytes) -> bytes:
    """`samples`, mono 16 kHz s16le, as a WAV file."""
    rate, width = SAMPLE_RATE, 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(samples), b"WAVE",
        b"fmt ", 16, 1, 1, rate, rate * width, width, 8 * width,
        b"data", len(samples),
    )  # fmt: skip
    return header + samples


def _samples(fd: int, region: Region) -> bytes:
    start = math.floor(region.start * SAMPLE_RATE) * 2
    end = math.ceil(region.end * SAMPLE_RATE) * 2
    return os.pread(fd, max(0, end - start), start)


def _time(value: object, top: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= top:
        raise ValueError("a time is outside the region")  # also refuses nan
    return float(value)


def _entry(item: object, top: float) -> tuple[dict[str, object], float, float]:
    """An entry of `words` or `segments`, with its start and end."""
    if not isinstance(item, dict):
        raise ValueError("an entry is not an object")
    start, end = _time(item.get("start"), top), _time(item.get("end"), top)
    if end < start:
        raise ValueError("an end is before its start")
    return item, start, end


def _entries(doc: dict[str, object], key: str) -> list[object]:
    items = doc.get(key)
    if items is None:
        return []
    if not isinstance(items, list) or len(items) > WORDS_MAX:
        raise ValueError(f"{key}: a list of at most {WORDS_MAX} entries is required")
    return items


def _text(value: object) -> str:
    if not isinstance(value, str) or len(value) > TEXT_MAX_CHARS:
        raise ValueError(f"a text of at most {TEXT_MAX_CHARS} characters is required")
    return value


def _split(text: str) -> Iterator[str]:
    """`text`'s words, a run longer than MAX_WORD_CHARS cut into pieces of at most that:
    Japanese, Chinese and Thai put no space between words."""
    for run in text.split():
        for i in range(0, len(run), MAX_WORD_CHARS):
            yield run[i : i + MAX_WORD_CHARS]


def _word(value: object) -> str:
    if not isinstance(value, str) or len(word := value.strip()) > MAX_WORD_CHARS:
        raise ValueError(f"a word of at most {MAX_WORD_CHARS} characters is required")
    return word


def parse_answer(data: bytes, region_s: float) -> RemoteAnswer:
    """A verbose JSON answer for a region of `region_s` seconds: `text` of at most
    TEXT_MAX_CHARS, and at most WORDS_MAX `words` ({word, start, end}) and `segments`
    ({start, end, text}), every time in [0, region_s + 1]; ValueError on anything else.
    Without `words`, each segment's text gives untimed words spanning it (`_split`), at
    most WORDS_MAX of them; an answer with text and no segment is one segment over the
    whole region."""
    if len(data) > RESPONSE_MAX_BYTES:
        raise ValueError("the answer is over its bound")
    doc = json.loads(data)
    if not isinstance(doc, dict):
        raise ValueError("the answer is not an object")
    text = _text(doc.get("text"))
    top = region_s + 1
    words = []
    for item in _entries(doc, "words"):
        w, start, end = _entry(item, top)
        if word := _word(w.get("word")):
            words.append((word, start, end))
    segments = []
    for item in _entries(doc, "segments"):
        seg, start, end = _entry(item, top)
        segments.append((_text(seg.get("text")), start, end))
    if words:
        return RemoteAnswer(tuple(words), timed=True)
    spans = segments or [(text, 0.0, region_s)]
    untimed = ((word, start, end) for said, start, end in spans for word in _split(said))
    words = list(itertools.islice(untimed, WORDS_MAX + 1))
    if len(words) > WORDS_MAX:
        raise ValueError(f"the segments hold over {WORDS_MAX} words")
    return RemoteAnswer(tuple(words), timed=False)


def _words(region: Region, answer: RemoteAnswer) -> list[RawWord]:
    """The answer's words in the recording's time, each held inside its region."""

    def at(t: float) -> float:
        return min(region.start + t, region.end)

    return [RawWord(text, at(s), at(e), answer.timed, None) for text, s, e in answer.words]


def _client(stt: SttConfig, token: str | None) -> httpx.AsyncClient:
    verify: ssl.SSLContext | bool = True
    if stt.remote_ca_file is not None:
        verify = ssl.create_default_context(cafile=str(stt.remote_ca_file))
    return httpx.AsyncClient(
        timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
        follow_redirects=False,  # a redirect would lead the speech to another host
        trust_env=False,  # no proxy, CA bundle or netrc from the environment
        verify=verify,
        headers={"Authorization": f"Bearer {token}"} if token else None,
        transport=transport,
    )


def _form(stt: SttConfig, language: str, vocabulary: Sequence[str]) -> Form:
    form: Form = {
        "model": stt.remote_model,
        "response_format": "verbose_json",
        "timestamp_granularities[]": ["word", "segment"],
        "temperature": "0",
    }
    if language != "auto":
        # The primary subtag (`pt` for `pt-BR`): the code such endpoints take.
        form["language"] = language.split("-", 1)[0]
    if vocabulary:
        form["prompt"] = ", ".join(vocabulary)
    return form


def _retry_after(response: httpx.Response) -> float | None:
    """The seconds `Retry-After` names, at most RETRY_AFTER_MAX_S; None when it names
    none (or a date)."""
    try:
        seconds = float(response.headers.get("Retry-After", ""))
    except ValueError:
        return None
    return min(max(seconds, 0.0), RETRY_AFTER_MAX_S) if math.isfinite(seconds) else None


async def _body(response: httpx.Response) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > RESPONSE_MAX_BYTES:
            raise RemoteUnavailable("the transcription endpoint's answer is over its bound")
    return bytes(body)


def _parsed(body: bytes, seconds: float) -> RemoteAnswer:
    try:
        return parse_answer(body, seconds)
    except (ValueError, RecursionError):
        raise RemoteUnavailable(
            "the transcription endpoint's answer is not a transcription"
        ) from None


async def _post(
    client: httpx.AsyncClient, url: str, wav: bytes, form: Form, seconds: float
) -> RemoteAnswer:
    """One region's answer. A 429, a 5xx, a timeout or a failed connection is tried
    again, after BACKOFF_S or the `Retry-After` given; any other status, a redirect
    included, or an answer that is not a transcription fails at once."""
    failure = ""
    files = {"file": ("region.wav", wav, "audio/wav")}
    for backoff in (*BACKOFF_S, None):
        retry_after = None
        try:
            async with client.stream("POST", url, data=form, files=files) as r:
                failure = f"the transcription endpoint answered {r.status_code}"
                if r.status_code == 200:
                    return _parsed(await _body(r), seconds)
                if r.status_code != 429 and r.status_code < 500:
                    raise RemoteUnavailable(failure)
                retry_after = _retry_after(r)
        except httpx.DecodingError:  # a body its Content-Encoding does not decode
            raise RemoteUnavailable(
                "the transcription endpoint's answer is not a transcription"
            ) from None
        except httpx.TimeoutException:
            failure = "the transcription endpoint did not answer in time"
        except httpx.TransportError:
            failure = "the transcription endpoint could not be reached"
        if backoff is None:
            break
        await sleep(backoff if retry_after is None else retry_after)
    raise RemoteUnavailable(failure)


async def transcribe_regions(
    stt: SttConfig,
    pcm: Path,
    regions: Sequence[Region],
    *,
    language: str,
    vocabulary: Sequence[str],
) -> list[RawWord]:
    """The words of the speech `regions` of the PCM in `pcm`, in the recording's time,
    the regions posted CONCURRENCY at a time; RemoteUnavailable once one region has no
    usable answer, or the answers hold over MAX_WORDS words (the bound on the model
    process's), which stops the others."""
    try:
        token = read_token(stt.remote_token_file) if stt.remote_token_file else None
    except (OSError, ValueError):
        raise RemoteUnavailable("the transcription endpoint's token file cannot be read") from None
    url = f"{stt.remote_url}/audio/transcriptions"
    form = _form(stt, language, vocabulary)
    todo = pieces(regions)
    answers: list[RemoteAnswer] = [RemoteAnswer((), timed=False)] * len(todo)
    queue = iter(enumerate(todo))  # shared by the workers: each takes the next region
    held = 0  # words in `answers`
    fd = os.open(pcm, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        async with _client(stt, token) as client:

            async def worker() -> None:
                nonlocal held
                for i, region in queue:
                    wav = wav_of(_samples(fd, region))
                    answers[i] = await _post(client, url, wav, form, region.end - region.start)
                    held += len(answers[i].words)
                    if held > MAX_WORDS:
                        raise RemoteUnavailable(
                            f"the transcription endpoint's answers hold over {MAX_WORDS} words"
                        )

            try:
                async with asyncio.TaskGroup() as tasks:
                    for _ in range(min(CONCURRENCY, len(todo))):
                        tasks.create_task(worker())
            except* RemoteUnavailable as failed:
                raise failed.exceptions[0] from None
    finally:
        os.close(fd)
    return [w for region, answer in zip(todo, answers, strict=True) for w in _words(region, answer)]
