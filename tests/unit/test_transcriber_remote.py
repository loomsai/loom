"""The transcriber's openai_compatible backend: what it posts for each speech region,
how it reads an answer, retries and fails, the settings it refuses, and that the local
backend never loads it. The endpoint is an httpx.MockTransport put in `remote.transport`;
the service tests run the real decode child and a stub model process."""

from __future__ import annotations

import array
import email.parser
import email.policy
import io
import json
import os
import socket
import sys
import threading
import time
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

import loom_extractor.stt
from loom_extractor import __main__ as entry
from loom_extractor import child, service
from loom_extractor.stt import model, pipeline, qualify, remote, startup, vad
from loom_extractor.stt.config import SttConfig
from loom_extractor.stt.model import ModelRequest, RawWord, Region
from loom_extractor.stt.options import parse_options
from loom_extractor.stt.profiles import REMOTE_OPTIONS, declared_by_profile
from tests.fixtures import transcriber_records as records
from tests.unit.test_transcriber_service import AUTH, CLIP, SPOKEN, TOKEN, _model

URL = "https://stt.example.com/v1"
ENDPOINT = f"{URL}/audio/transcriptions"
RATE = 16_000
Answer = Callable[[httpx.Request], httpx.Response]
landlock = pytest.mark.skipif(
    sys.platform != "linux" or child.landlock_abi() < 1,
    reason="a job's children need Linux with Landlock",
)


class Endpoint:
    """The transcription endpoint: each request kept, each answered by the next of
    `answers` (the last one repeats), or by `answer` when given."""

    def __init__(self, *answers: Answer) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return answer(request)


def _endpoint(monkeypatch: pytest.MonkeyPatch, *answers: Answer) -> Endpoint:
    endpoint = Endpoint(*answers)
    monkeypatch.setattr(remote, "transport", httpx.MockTransport(endpoint))
    return endpoint


def _form(request: httpx.Request) -> tuple[dict[str, list[str]], bytes]:
    """The multipart fields of `request` beside its file's bytes."""
    head = b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n"
    message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + request.content)
    fields: dict[str, list[str]] = {}
    wav = b""
    for part in message.iter_parts():
        payload = part.get_payload(decode=True)
        assert isinstance(payload, bytes)
        if part.get_filename():
            wav = payload
        else:
            name = part.get_param("name", header="content-disposition")
            fields.setdefault(str(name), []).append(payload.decode())
    return fields, wav


def _seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, RATE)
        return w.getnframes() / RATE


def _first_sample(wav: bytes) -> int:
    with wave.open(io.BytesIO(wav)) as w:
        return int(array.array("h", w.readframes(1))[0])


def _json(doc: object, status: int = 200) -> Answer:
    return lambda request: httpx.Response(status, json=doc)


def _words(*words: tuple[str, float, float], text: str = "") -> dict[str, Any]:
    return {
        "text": text or " ".join(w for w, _, _ in words),
        "words": [{"word": w, "start": s, "end": e} for w, s, e in words],
        "segments": [],
    }


def _status(status: int, **headers: str) -> Answer:
    return lambda request: httpx.Response(status, headers=headers)


def _pcm(tmp_path: Path, seconds: int) -> Path:
    """`seconds` of PCM whose every sample holds the second it is in."""
    path = tmp_path / "audio.pcm"
    samples = array.array("h", (s for s in range(seconds) for _ in range(RATE)))
    path.write_bytes(samples.tobytes())
    return path


def _stt(tmp_path: Path, **settings: Any) -> SttConfig:
    token = tmp_path / "token"
    if not token.exists():
        token.write_text("remote-token\n")
    return SttConfig(
        backend="openai_compatible",
        models_dir=tmp_path / "models",
        work_dir=tmp_path / "work",
        remote_url=URL,
        remote_model="speech-large",
        remote_token_file=token,
        **settings,
    )


async def _transcribe(
    tmp_path: Path,
    regions: tuple[Region, ...],
    *,
    language: str = "auto",
    vocabulary: tuple[str, ...] = (),
    seconds: int = 80,
) -> list[RawWord]:
    pcm = tmp_path / "audio.pcm"
    if not pcm.exists():
        _pcm(tmp_path, seconds)
    return await remote.transcribe_regions(
        _stt(tmp_path), pcm, regions, language=language, vocabulary=vocabulary
    )


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Each wait between attempts, in seconds, taken at once."""
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(remote, "sleep", sleep)
    return waits


async def test_each_region_is_posted_as_wav_of_at_most_30_s_with_the_endpoint_s_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    endpoint = _endpoint(monkeypatch, _json(_words()))
    await _transcribe(tmp_path, (Region(0.5, 9.0), Region(10.0, 75.0)))
    assert [str(r.url) for r in endpoint.requests] == [ENDPOINT] * 4
    assert {r.headers["authorization"] for r in endpoint.requests} == {"Bearer remote-token"}
    sent = [_form(r) for r in endpoint.requests]
    # The long region cut at 30 s, each piece in order from its own start.
    assert sorted(round(_seconds(wav), 3) for _, wav in sent) == [5.0, 8.5, 30.0, 30.0]
    assert sorted(_first_sample(wav) for _, wav in sent) == [0, 10, 40, 70]
    for fields, _ in sent:
        assert fields == {
            "model": ["speech-large"],
            "response_format": ["verbose_json"],
            "timestamp_granularities[]": ["word", "segment"],
            "temperature": ["0"],
        }


async def test_a_language_and_a_vocabulary_are_sent_only_when_the_call_has_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The language as its primary subtag, the code an OpenAI-style endpoint takes."""
    endpoint = _endpoint(monkeypatch, _json(_words()))
    await _transcribe(tmp_path, (Region(1.0, 3.0),), language="pt-BR", vocabulary=("Acme", "Loom"))
    await _transcribe(tmp_path, (Region(1.0, 3.0),), language="yue")
    first, second = (_form(r)[0] for r in endpoint.requests)
    assert (first["language"], first["prompt"]) == (["pt"], ["Acme, Loom"])
    assert second["language"] == ["yue"] and "prompt" not in second


async def test_a_piece_shorter_than_voice_activity_keeps_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run just over the longest region is cut at the quietest frame of its last span,
    a pad frame past the speech, and leaves 72 ms of pad alone: an endpoint may refuse
    audio that short, and it holds no speech."""
    regions = tuple(vad.frames_to_regions([0.9] * 931 + [0.1] * 69, vad.FRAME / RATE))
    assert regions == (Region(0.0, 29.92), Region(29.92, 29.992))
    endpoint = _endpoint(monkeypatch, _json(_words(("Hi.", 0.0, 0.5))))
    assert [w.text for w in await _transcribe(tmp_path, regions)] == ["Hi."]
    assert [round(_seconds(_form(r)[1]), 3) for r in endpoint.requests] == [29.92]
    # Nor is the sliver left past a cut of a region the model process answered too long.
    assert remote.pieces([Region(40.0, 70.1)]) == [Region(40.0, 70.0)]


async def test_words_are_rebased_to_the_recording_and_held_inside_their_region(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _endpoint(monkeypatch, _json(_words(("Good", 0.5, 0.8), ("morning.", 1.0, 2.9))))
    words = await _transcribe(tmp_path, (Region(10.0, 12.0),))
    assert words == [
        RawWord("Good", 10.5, 10.8, True, None),
        RawWord("morning.", 11.0, 12.0, True, None),  # past the region, by under a second
    ]


async def test_an_answer_without_word_times_gives_untimed_words_over_their_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    segments = {
        "text": "Hello there.",
        "segments": [{"start": 1, "end": 2, "text": "Hello there."}],
    }
    _endpoint(monkeypatch, _json(segments))
    words = await _transcribe(tmp_path, (Region(10.0, 15.0),))
    assert words == [
        RawWord("Hello", 11.0, 12.0, False, None),
        RawWord("there.", 11.0, 12.0, False, None),
    ]
    # Text alone is one segment over the whole region.
    assert remote.parse_answer(b'{"text": "Hi."}', 4.0) == remote.RemoteAnswer(
        (("Hi.", 0.0, 4.0),), timed=False
    )


# 260 characters of Japanese with no space, a fast speaker's 30 s.
JAPANESE = ("今日は会議の議題を確認します。" * 18)[:260]


async def test_a_language_written_without_spaces_reads_back_its_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Japanese puts no space between words, so a text holds a run longer than a word
    may be. Timed, the words are the endpoint's; untimed, the run is cut into words of
    at most MAX_WORD_CHARS over its segment."""
    cut = model.MAX_WORD_CHARS
    timed = _words(
        *[(JAPANESE[i : i + 4], i / 10, i / 10 + 0.4) for i in range(0, len(JAPANESE), 4)],
        text=JAPANESE,
    )
    untimed = {"text": JAPANESE, "segments": [{"start": 0, "end": 30, "text": JAPANESE}]}
    _endpoint(monkeypatch, _json(timed), _json(untimed))
    words = await _transcribe(tmp_path, (Region(10.0, 40.0),))
    assert "".join(w.text for w in words) == JAPANESE and all(w.timed for w in words)
    assert len(words) == len(JAPANESE) // 4
    words = await _transcribe(tmp_path, (Region(10.0, 40.0),))
    assert words == [
        RawWord(JAPANESE[:cut], 10.0, 40.0, False, None),
        RawWord(JAPANESE[cut:], 10.0, 40.0, False, None),
    ]


async def test_a_busy_endpoint_is_tried_again_after_the_wait_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slept: list[float]
) -> None:
    endpoint = _endpoint(
        monkeypatch, _status(429, **{"Retry-After": "7"}), _json(_words(("Hi.", 0.0, 0.5)))
    )
    words = await _transcribe(tmp_path, (Region(1.0, 3.0),))
    assert [w.text for w in words] == ["Hi."]
    assert (len(endpoint.requests), slept) == (2, [7.0])


async def test_a_retry_after_past_its_cap_waits_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slept: list[float]
) -> None:
    _endpoint(monkeypatch, _status(503, **{"Retry-After": "3600"}), _json(_words()))
    await _transcribe(tmp_path, (Region(1.0, 3.0),))
    assert slept == [remote.RETRY_AFTER_MAX_S]


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        (_status(503), "the transcription endpoint answered 503"),
        (_status(429), "the transcription endpoint answered 429"),
        (
            lambda request: (_ for _ in ()).throw(httpx.ConnectTimeout("slow")),
            "the transcription endpoint did not answer in time",
        ),
        (
            lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused")),
            "the transcription endpoint could not be reached",
        ),
    ],
)
async def test_three_failed_attempts_are_remote_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slept: list[float],
    answer: Answer,
    named: str,
) -> None:
    endpoint = _endpoint(monkeypatch, answer)
    with pytest.raises(pipeline.RemoteUnavailable, match=f"^{named}$"):
        await _transcribe(tmp_path, (Region(1.0, 3.0),))
    assert (len(endpoint.requests), slept) == (3, list(remote.BACKOFF_S))


@pytest.mark.parametrize("status", [302, 400, 401, 404, 413])
async def test_any_other_status_fails_at_once_and_a_redirect_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slept: list[float], status: int
) -> None:
    moved = {"Location": "https://elsewhere.example.com/v1/audio/transcriptions"}
    endpoint = _endpoint(monkeypatch, _status(status, **moved))
    with pytest.raises(pipeline.RemoteUnavailable, match=f"answered {status}$"):
        await _transcribe(tmp_path, (Region(1.0, 3.0),))
    assert [str(r.url) for r in endpoint.requests] == [ENDPOINT] and slept == []


def _many_words(n: int) -> dict[str, Any]:
    return _words(*[("a", 0.0, 0.1)] * n)


def _many_segment_words(n: int) -> dict[str, Any]:
    """`n` untimed words over two segments, each within the text bound."""
    texts = ["a " * (n // 2), "a " * (n - n // 2)]
    return {"text": "", "segments": [{"start": 0, "end": 1, "text": t} for t in texts]}


def _long_runs(n: int) -> dict[str, Any]:
    """Segments of runs with no space, at the text bound, that cut into at least `n`
    untimed words."""
    per_segment = remote.TEXT_MAX_CHARS // model.MAX_WORD_CHARS
    run = {"start": 0, "end": 1, "text": "x" * remote.TEXT_MAX_CHARS}
    return {"text": "", "segments": [run] * -(-n // per_segment)}


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        (
            lambda request: httpx.Response(200, content=b" " * (remote.RESPONSE_MAX_BYTES + 1)),
            "answer is over its bound",
        ),
        (_json(_many_words(remote.WORDS_MAX + 1)), "answer is not a transcription"),
        (_json(_words(("late", 2.5, 3.1))), "answer is not a transcription"),  # region 2 s
        (_json(_words(("back", 1.0, 0.5))), "answer is not a transcription"),
        (_json({"text": "x" * (remote.TEXT_MAX_CHARS + 1)}), "answer is not a transcription"),
        (_json(_words(("x" * (model.MAX_WORD_CHARS + 1), 0.0, 0.5))), "not a transcription"),
        # Untimed, the segments' texts are the words: they hold no more than words may.
        (_json(_many_segment_words(remote.WORDS_MAX + 1)), "answer is not a transcription"),
        (_json({"text": "a " * (remote.WORDS_MAX + 1)}), "answer is not a transcription"),
        # A run with no space counts as the words it is cut into.
        (_json(_long_runs(remote.WORDS_MAX + 1)), "answer is not a transcription"),
        (_json({"text": 7}), "answer is not a transcription"),
        (_json(["a list"]), "answer is not a transcription"),
        (lambda request: httpx.Response(200, content=b"<html>"), "answer is not a transcription"),
        (
            lambda request: httpx.Response(
                200, content=b"not gzip", headers={"Content-Encoding": "gzip"}
            ),
            "answer is not a transcription",
        ),
    ],
)
async def test_an_answer_out_of_its_bounds_is_remote_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Answer, named: str
) -> None:
    endpoint = _endpoint(monkeypatch, answer)
    with pytest.raises(pipeline.RemoteUnavailable, match=named):
        await _transcribe(tmp_path, (Region(1.0, 3.0),))
    assert len(endpoint.requests) == 1  # the same answer would come again


@pytest.mark.parametrize("answer", [_many_words, _many_segment_words])
async def test_the_most_words_an_answer_may_hold_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Callable[[int], dict[str, Any]]
) -> None:
    _endpoint(monkeypatch, _json(answer(remote.WORDS_MAX)))
    assert len(await _transcribe(tmp_path, (Region(1.0, 3.0),))) == remote.WORDS_MAX


async def test_a_job_s_answers_hold_no_more_words_than_the_model_process_may_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each region answered with the most words an answer may hold: a job reads
    model.MAX_WORDS in all, and fails at the region past them, sending no more."""
    endpoint = _endpoint(monkeypatch, _json(_many_words(remote.WORDS_MAX)))
    most = model.MAX_WORDS // remote.WORDS_MAX
    regions = tuple(Region(float(i), i + 1.0) for i in range(most + 10))
    assert len(await _transcribe(tmp_path, regions[:most])) == model.MAX_WORDS
    endpoint.requests.clear()
    with pytest.raises(pipeline.RemoteUnavailable, match="answers hold over 200000 words$"):
        await _transcribe(tmp_path, regions)
    assert len(endpoint.requests) <= most + remote.CONCURRENCY


async def test_the_client_takes_no_proxy_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """httpx mounts an environment's proxy only on a client that trusts it and has no
    transport of its own, so the network client is read here, beside a call."""
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://proxy.example.com:3128")
    async with remote._client(_stt(tmp_path), "remote-token") as client:
        assert (client.trust_env, client.follow_redirects) == (False, False)
    endpoint = _endpoint(monkeypatch, _json(_words(("Hi.", 0.0, 0.5))))
    assert [w.text for w in await _transcribe(tmp_path, (Region(1.0, 3.0),))] == ["Hi."]
    assert [r.url.host for r in endpoint.requests] == ["stt.example.com"]


async def test_the_token_file_is_read_at_each_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    endpoint = _endpoint(monkeypatch, _json(_words()))
    await _transcribe(tmp_path, (Region(1.0, 3.0),))
    (tmp_path / "token").write_text("rotated-token")
    await _transcribe(tmp_path, (Region(1.0, 3.0),))
    assert [r.headers["authorization"] for r in endpoint.requests] == [
        "Bearer remote-token",
        "Bearer rotated-token",
    ]
    (tmp_path / "token").write_text("\n")  # emptied: no token to send
    with pytest.raises(pipeline.RemoteUnavailable, match="token file cannot be read"):
        await _transcribe(tmp_path, (Region(1.0, 3.0),))
    assert len(endpoint.requests) == 2


def _env(tmp_path: Path, **remote_env: str) -> dict[str, str]:
    (tmp_path / "token").write_text("remote-token\n")
    env = {
        "LOOM_EXTRACTOR_TOKEN": TOKEN,
        "LOOM_EXTRACTOR_STT": "on",
        "LOOM_EXTRACTOR_STT_MODELS_DIR": str(tmp_path / "models"),
        "LOOM_EXTRACTOR_STT_WORK_DIR": str(tmp_path / "work"),
        "LOOM_EXTRACTOR_STT_BACKEND": "openai_compatible",
        "LOOM_EXTRACTOR_STT_REMOTE_URL": URL + "/",
        "LOOM_EXTRACTOR_STT_REMOTE_MODEL": "speech-large",
        "LOOM_EXTRACTOR_STT_REMOTE_TOKEN_FILE": str(tmp_path / "token"),
    }
    return env | {f"LOOM_EXTRACTOR_STT_REMOTE_{k}": v for k, v in remote_env.items()}


def test_the_remote_settings_are_read_with_the_url_s_last_slash_dropped(tmp_path: Path) -> None:
    stt = service.Config.from_env(_env(tmp_path, LANGUAGES="en, de,en")).stt
    assert stt is not None
    assert (stt.backend, stt.remote_url, stt.remote_model) == (
        "openai_compatible",
        URL,
        "speech-large",
    )
    assert (stt.remote_token_file, stt.remote_ca_file) == (tmp_path / "token", None)
    assert stt.remote_languages == ("en", "de")
    assert service.Config.from_env(_env(tmp_path)).stt.remote_languages == ("*",)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        ({"URL": "http://stt.example.com/v1"}, "REMOTE_URL must be an https URL"),
        ({"URL": "https://stt.example.com/v1?key=x"}, "REMOTE_URL must be an https URL"),
        ({"URL": "https://user@stt.example.com/v1"}, "REMOTE_URL must be an https URL"),
        ({"URL": "https:///v1"}, "REMOTE_URL must be an https URL"),
        ({"URL": "https://stt.example.com:99999/v1"}, "REMOTE_URL must be an https URL"),
        ({"MODEL": ""}, "REMOTE_MODEL must be set for the openai_compatible backend"),
        ({"MODEL": "a model"}, "REMOTE_MODEL must be 1 to 80 letters"),
        ({"MODEL": "m" * 81}, "REMOTE_MODEL must be 1 to 80 letters"),
        ({"TOKEN_FILE": "/nonexistent/token"}, "REMOTE_TOKEN_FILE must be a readable file"),
        ({"CA_FILE": "/nonexistent/ca.pem"}, "REMOTE_CA_FILE must be a readable file of PEM"),
        ({"LANGUAGES": "en_US"}, "REMOTE_LANGUAGES must be \\* or BCP-47 tags"),
        ({"LANGUAGES": "en,*"}, "REMOTE_LANGUAGES must be \\* or BCP-47 tags"),
    ],
)
def test_a_remote_setting_out_of_its_bound_refuses_the_start(
    tmp_path: Path, settings: dict[str, str], named: str
) -> None:
    with pytest.raises(SystemExit, match=named):
        service.Config.from_env(_env(tmp_path, **settings))


def test_a_token_file_or_ca_file_that_holds_no_token_or_certificate_refuses_the_start(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path)
    (tmp_path / "token").write_text("\n")
    with pytest.raises(SystemExit, match="REMOTE_TOKEN_FILE must be a readable file: the token"):
        service.Config.from_env(env)
    (tmp_path / "token").write_text("remote-token")
    (tmp_path / "ca.pem").write_text("not a certificate")
    with pytest.raises(SystemExit, match="REMOTE_CA_FILE must be a readable file of PEM"):
        service.Config.from_env(
            env | {"LOOM_EXTRACTOR_STT_REMOTE_CA_FILE": str(tmp_path / "ca.pem")}
        )


def test_a_remote_setting_on_the_local_backend_refuses_the_start(tmp_path: Path) -> None:
    env = _env(tmp_path) | {"LOOM_EXTRACTOR_STT_BACKEND": "local"}
    with pytest.raises(SystemExit, match="REMOTE_MODEL is set but LOOM_EXTRACTOR_STT_BACKEND is"):
        service.Config.from_env(env)


def test_a_remote_route_declares_its_settings_and_takes_a_vocabulary(tmp_path: Path) -> None:
    stt = _stt(tmp_path, remote_languages=("en", "de"))
    caps = declared_by_profile(stt).formats["audio"]
    assert caps.options == REMOTE_OPTIONS and "vocabulary" in caps.options
    assert (caps.speakers, caps.word_times, caps.word_confidence) == (True, True, False)
    assert (caps.languages, caps.backend, caps.model) == (
        ("en", "de"),
        "openai_compatible",
        "speech-large",
    )
    assert caps.parser_version == "1+cpu+openai_compatible+speech-large"


@pytest.mark.parametrize(
    ("params", "named"),
    [
        ({"vocabulary": "Acme"}, "vocabulary: a JSON list of at most 100 terms"),
        ({"vocabulary": '{"a": 1}'}, "vocabulary: a JSON list"),
        ({"vocabulary": json.dumps(["t"] * 101)}, "vocabulary: a JSON list of at most 100"),
        ({"vocabulary": json.dumps(["x" * 65])}, "vocabulary: a JSON list"),
        ({"vocabulary": json.dumps([""])}, "vocabulary: a JSON list"),
        ({"vocabulary": json.dumps(["a\nb"])}, "vocabulary: a JSON list"),
        ({"vocabulary": json.dumps([7])}, "vocabulary: a JSON list"),
        ({"language": "en_US"}, "language: auto or a language tag such as en or pt-BR"),
    ],
)
def test_a_remote_route_s_option_out_of_its_bound_is_refused(
    tmp_path: Path, params: dict[str, str], named: str
) -> None:
    stt = _stt(tmp_path)
    caps = declared_by_profile(stt).formats["audio"]
    with pytest.raises(service.Refused) as refused:
        parse_options(params, caps, stt)
    assert refused.value.code == "invalid_option" and str(refused.value).startswith(named)
    opts = parse_options({"language": "sv-FI", "vocabulary": '["Acme", "Loom"]'}, caps, stt)
    assert (opts.language, opts.vocabulary) == ("sv-FI", ("Acme", "Loom"))


def test_a_remote_backend_declares_only_what_a_record_of_its_own_model_qualifies(
    tmp_path: Path,
) -> None:
    stt = _stt(tmp_path)
    # The image's record measured the local models: never read for an endpoint.
    assert qualify.load(stt) is None
    assert dict(qualify.declared(None, stt).formats) == {}
    assert dict(qualify.declared(records.passing(), stt).formats) == {}  # another model
    assert set(qualify.declared(records.passing(stt), stt).formats) == {"audio", "video"}


def test_in_regions_mode_the_model_process_never_loads_a_recognizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from loom_extractor.stt import align, diarize, vad

    regions = [Region(0.5, 9.0), Region(10.0, 20.0)]
    monkeypatch.setattr(vad, "speech_regions", lambda audio, models: regions)
    monkeypatch.setattr(diarize, "segments", lambda audio, models, threads: [])

    def recognize(*args: object) -> list[RawWord]:
        raise AssertionError("the recognizer ran in regions mode")

    monkeypatch.setattr(align, "recognize", recognize)
    pcm = _pcm(tmp_path, 20)
    fd = os.open(pcm, os.O_RDONLY)
    try:
        out = model.run(ModelRequest("regions", "cpu", str(tmp_path), 1, True, 20.0), fd)
    finally:
        os.close(fd)
    assert (out.regions, out.words) == (tuple(regions), ())


# A stub model process: it must be asked for regions alone, and answers two speakers.
REGIONS = """
assert request.mode == "regions", request.mode
regions = (Region(0.5, 9.0), Region(10.0, 20.0))
speakers = (SpeakerSegment(0.5, 9.0, 0), SpeakerSegment(10.0, 20.0, 1))
return ModelOutput(18.5, regions, speakers, ())
"""


def _by_length(request: httpx.Request) -> httpx.Response:
    """Words for each of REGIONS' two regions, told apart by length."""
    first = _seconds(_form(request)[1]) < 9
    words = (("Good", 0.5, 0.8), ("morning.", 0.9, 1.4)) if first else (("Hello", 0.5, 0.9),)
    return httpx.Response(200, json=_words(*words))


def _client(tmp_path: Path, **settings: Any) -> httpx.AsyncClient:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    stt = _stt(tmp_path, **settings)
    app = service.create_app(service.Config(token=TOKEN, stt=stt), declared_by_profile(stt))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x")


async def _post(tmp_path: Path, **params: str) -> httpx.Response:
    async with _client(tmp_path) as c:
        return await c.post(
            "/v1/extract",
            params={"format": "audio", **params},
            content=CLIP.read_bytes(),
            headers=AUTH,
        )


@landlock
async def test_a_remote_job_sends_the_speech_regions_and_answers_their_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _model(tmp_path, monkeypatch, REGIONS)
    endpoint = _endpoint(monkeypatch, _by_length)
    async with _client(tmp_path) as c:
        caps = (await c.get("/v1/capabilities", headers=AUTH)).json()["formats"][0]
    assert caps["options"] == list(REMOTE_OPTIONS)
    assert caps["media"]["languages"] == ["*"] and caps["media"]["word_confidence"] is False
    r = await _post(tmp_path, language="sv-FI", vocabulary='["Acme"]')
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["parser_version"] == "1+cpu+openai_compatible+speech-large"
    turns = doc["transcript"]["turns"]
    assert [(t["speaker"], t["text"]) for t in turns] == [
        ("Speaker 1", "Good morning."),
        ("Speaker 2", "Hello"),
    ]
    assert [w["start"] for t in turns for w in t["words"]] == [1.0, 1.4, 10.5]
    assert doc["coverage"]["lost"] == ["word_confidence"]
    assert sorted(round(_seconds(_form(r)[1]), 1) for r in endpoint.requests) == [8.5, 10.0]
    assert {_form(r)[0]["language"][0] for r in endpoint.requests} == {"sv"}
    assert list((tmp_path / "work").iterdir()) == []


@landlock
def test_the_largest_vocabulary_reaches_the_endpoint_through_the_image_s_http_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """100 terms of 64 characters outside ASCII, escaped as the server's JSON escapes them,
    are a query of over 50 KB. Sent over a socket to uvicorn with the options `_serve`
    gives it and h11, the image's parser (it has no httptools), they reach the endpoint."""
    _model(tmp_path, monkeypatch, REGIONS)
    endpoint = _endpoint(monkeypatch, _by_length)
    (tmp_path / "work").mkdir()
    stt = _stt(tmp_path)
    options: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, host, port, **kw: options.update(kw, app=app))
    entry._serve(service.Config(token=TOKEN, stt=stt), 0, declared_by_profile(stt))
    server = uvicorn.Server(uvicorn.Config(**options, http="h11", log_config=None))
    terms = [chr(0x4E00 + i) * 64 for i in range(100)]
    with socket.socket() as sock:
        # A receive buffer of a few KiB: the head arrives in pieces, as across a network.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.bind(("127.0.0.1", 0))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            while not server.started and thread.is_alive():
                time.sleep(0.01)
            r = httpx.post(
                f"http://127.0.0.1:{sock.getsockname()[1]}/v1/extract",
                params={"format": "audio", "vocabulary": json.dumps(terms)},
                content=CLIP.read_bytes(),
                headers=AUTH,
                timeout=60,
            )
        finally:
            server.should_exit = True
            thread.join()
    assert len(str(r.request.url)) > 50_000
    assert r.status_code == 200, r.text
    assert [_form(request)[0]["prompt"] for request in endpoint.requests] == [
        [", ".join(terms)]
    ] * 2


@landlock
async def test_an_endpoint_without_word_times_loses_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _model(tmp_path, monkeypatch, REGIONS)
    segments = {
        "text": "Hello there.",
        "segments": [{"start": 0, "end": 2, "text": "Hello there."}],
    }
    _endpoint(monkeypatch, _json(segments))
    r = await _post(tmp_path)
    assert r.status_code == 200, r.text
    doc = r.json()
    assert all(w["start"] is None for t in doc["transcript"]["turns"] for w in t["words"])
    assert doc["coverage"]["lost"] == ["word_times", "word_confidence"]


@landlock
async def test_an_endpoint_that_keeps_failing_is_503_remote_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slept: list[float]
) -> None:
    _model(tmp_path, monkeypatch, REGIONS)
    endpoint = _endpoint(monkeypatch, _status(503))
    r = await _post(tmp_path)
    error = r.json()["error"]
    assert (r.status_code, error["code"]) == (503, "remote_unavailable")
    assert error["message"] == "the transcription endpoint answered 503"
    assert 3 <= len(endpoint.requests) <= 6  # the second region stops once the first fails
    assert list((tmp_path / "work").iterdir()) == []


@landlock
async def test_a_local_job_never_loads_the_remote_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(sys.modules, "loom_extractor.stt.remote")
    monkeypatch.delattr(loom_extractor.stt, "remote")
    _model(tmp_path, monkeypatch, SPOKEN)
    work = tmp_path / "work"
    work.mkdir()
    stt = SttConfig(models_dir=tmp_path / "models", work_dir=work)
    app = service.create_app(service.Config(token=TOKEN, stt=stt), declared_by_profile(stt))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x") as c:
        r = await c.post("/v1/extract?format=audio", content=CLIP.read_bytes(), headers=AUTH)
    assert r.status_code == 200, r.text
    assert "loom_extractor.stt.remote" not in sys.modules


def test_an_endpoint_the_startup_check_cannot_reach_stops_the_start_naming_its_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreachable(*args: object) -> pipeline.Transcribed:
        raise pipeline.RemoteUnavailable("the transcription endpoint could not be reached")

    monkeypatch.setattr(startup, "_transcribe", unreachable)
    stt = _stt(tmp_path)
    config = service.Config(token=TOKEN, stt=stt)
    with pytest.raises(SystemExit) as stopped:
        startup.check_capabilities(config, declared_by_profile(stt))
    assert str(stopped.value).endswith(
        "the transcription endpoint could not be reached, at https://stt.example.com"
    )


def test_an_endpoint_that_times_no_word_of_the_clip_is_declared_without_word_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = json.loads(startup.REFERENCE.read_text())["turns"]
    for turn in turns:
        for word in turn["words"]:
            word["start"], word["confidence"] = None, None
    artifact = json.dumps({"transcript": {"turns": turns}}).encode()

    async def transcribed(*args: object) -> pipeline.Transcribed:
        return pipeline.Transcribed(artifact, startup.CLIP_SECONDS, 40.0, 2, 300)

    monkeypatch.setattr(startup, "_transcribe", transcribed)
    stt = _stt(tmp_path)
    config = service.Config(token=TOKEN, stt=stt)
    declared = startup.check_capabilities(config, declared_by_profile(stt))
    assert [caps.word_times for caps in declared.formats.values()] == [False, False]
