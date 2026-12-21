"""The transcriber's HTTP service (`LOOM_EXTRACTOR_STT=on`): what it declares, the
options it takes, its refusals, one job a slot, the working directory left empty
whatever ends a call, and the model process's confinement. The decode child is real
and reads the media fixtures; the model process is a stub module whose `run` is a
test's body, run under the model process's own confinement and limits."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from loom_extractor import child, service
from loom_extractor.stt import pipeline, startup
from loom_extractor.stt.config import SttConfig
from loom_extractor.stt.decode import Probe
from loom_extractor.stt.profiles import Declared, declared_by_profile

TOKEN = "t" * 24
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MEDIA = Path(__file__).resolve().parents[1] / "fixtures" / "media"
CLIP = startup.CLIP
# Every job's decode child confines itself with Landlock, as the transcriber's start requires.
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or child.landlock_abi() < 1,
    reason="the transcriber needs Linux with Landlock",
)

# The stub model's default answer: two speakers, each long enough to keep a label
# (`diarize.MIN_SPEAKER_S`), with words in a speech region.
SPOKEN = """
regions = (Region(0.5, 9.0), Region(10.0, 20.0))
speakers = (SpeakerSegment(0.5, 9.0, 0), SpeakerSegment(10.0, 20.0, 1))
words = (
    RawWord("Good", 1.0, 1.3, True, -0.1),
    RawWord("morning.", 1.4, 1.9, True, -0.3),
    RawWord("Hello", 10.5, 10.9, True, -0.2),
    RawWord("there.", 11.0, 11.4, True, -0.05),
)
return ModelOutput(18.5, regions, speakers, words)
"""


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


def _stt(work: Path, **settings: Any) -> SttConfig:
    return SttConfig(models_dir=work.parent / "models", work_dir=work, **settings)


def _app(
    work: Path, *, declared: Declared | None = None, private_dir: str = "", **settings: Any
) -> Any:
    stt = _stt(work, **settings)
    config = service.Config(token=TOKEN, private_dir=private_dir, stt=stt)
    return service.create_app(config, declared or declared_by_profile(stt))


def _client(work: Path, **settings: Any) -> httpx.AsyncClient:
    app = _app(work, **settings)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x")


def _model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str = SPOKEN) -> None:
    """Run each job's model process from a stub module whose `run` is `body`. The
    module sits apart from the work directory, which the model process may not read."""
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    (stubs / "stub_model.py").write_text(
        "import json, os, resource, sys, threading, time\n"
        "from loom_extractor.stt import model\n"
        "from loom_extractor.stt.model import ModelOutput, RawWord, Region, SpeakerSegment\n\n"
        "def run(request, fd):\n"
        + textwrap.indent(textwrap.dedent(body), "    ")
        + "\nmodel.run = run\nsys.exit(model.main(sys.argv))\n"
    )
    monkeypatch.setattr(pipeline, "_MODEL_MODULE", "stub_model")
    monkeypatch.setattr(service, "_PACKAGE_ROOT", f"{stubs}{os.pathsep}{service._PACKAGE_ROOT}")


def _spawned(monkeypatch: pytest.MonkeyPatch, limits: list[Any] | None = None) -> list[int]:
    """The pid of each child a job starts (probe, decode, model), as it starts it, and
    into `limits` the limits on its command line."""
    pids: list[int] = []
    spawn = asyncio.create_subprocess_exec

    async def recording(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await spawn(*args, **kwargs)
        pids.append(proc.pid)
        if limits is not None:
            limits.append(json.loads(args[-1]))
        return proc

    monkeypatch.setattr(pipeline.asyncio, "create_subprocess_exec", recording)
    return pids


async def _post(work: Path, path: Path, *, fmt: str = "audio", **params: str) -> httpx.Response:
    async with _client(work) as c:
        return await c.post(
            "/v1/extract",
            params={"format": fmt, "name": path.name, **params},
            content=_bytes(path),
            headers=AUTH,
        )


def _left(work: Path) -> list[str]:
    """What a job left in the work directory: nothing, whatever ended it."""
    return sorted(p.name for p in work.iterdir())


def _bytes(path: Path) -> bytes:
    return path.read_bytes()


def _code(r: httpx.Response) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["code"]


async def test_capabilities_declare_audio_and_video_with_their_media_blocks(work: Path) -> None:
    async with _client(work) as c:
        assert (await c.get("/healthz")).status_code == 200
        r = await c.get("/v1/capabilities", headers=AUTH)
    doc = r.json()
    assert (doc["contract_version"], doc["extractor"]["name"]) == (1, "loom-transcriber")
    assert doc["max_bytes"] == 2 * 1024**3
    assert [f["format"] for f in doc["formats"]] == ["audio", "video"]
    audio = doc["formats"][0]
    assert audio["options"] == ["language", "diarize", "max_media_seconds", "deadline_factor"]
    media = audio["media"]
    assert (media["speakers"], media["word_times"], media["word_confidence"]) == (True,) * 3
    assert (media["backend"], media["profile"], media["max_media_seconds"]) == (
        "local",
        "cpu",
        7200,
    )
    assert "en" in media["languages"] and "options" not in media


async def test_every_v1_call_needs_the_token(work: Path) -> None:
    async with _client(work) as c:
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}):
            r = await c.get("/v1/capabilities", headers=headers)
            assert _code(r) == (401, "unauthorized")
            r = await c.post("/v1/extract?format=audio", content=b"x", headers=headers)
            assert _code(r) == (401, "unauthorized")
    assert _left(work) == []


@pytest.mark.parametrize(
    ("params", "named"),
    [
        ({"vocabulary": "Loom"}, "vocabulary: this route takes no such option"),
        ({"speed": "2"}, "speed: this route takes no such option"),
        ({"language": "xx"}, "language: auto or one of"),
        ({"diarize": "yes"}, "diarize: true or false"),
        ({"max_media_seconds": "0"}, "max_media_seconds: a whole number of 1 to 7200"),
        ({"max_media_seconds": "7201"}, "max_media_seconds: a whole number of 1 to 7200"),
        ({"max_media_seconds": "\u00b2"}, "max_media_seconds: a whole number of 1 to 7200"),
        ({"max_media_seconds": "1" * 5000}, "max_media_seconds: a whole number of 1 to 7200"),
        ({"deadline_factor": "5"}, "deadline_factor: a number of 0.1 to 4.0"),
        ({"deadline_factor": "nan"}, "deadline_factor: a number of 0.1 to 4.0"),
    ],
)
async def test_an_option_out_of_its_bound_is_invalid_and_named(
    work: Path, params: dict[str, str], named: str
) -> None:
    async with _client(work) as c:
        r = await c.post("/v1/extract", params={"format": "audio", **params}, headers=AUTH)
    assert _code(r) == (422, "invalid_option")
    assert r.json()["error"]["message"].startswith(named)
    assert _left(work) == []


async def test_diarize_on_a_route_without_speakers_is_invalid(work: Path) -> None:
    caps = declared_by_profile(_stt(work)).formats["audio"]
    app = _app(work, declared=Declared({"audio": replace(caps, speakers=False)}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x") as c:
        r = await c.post("/v1/extract?format=audio&diarize=true", headers=AUTH)
        assert r.json()["error"]["message"] == "diarize: this route has no speakers capability"
        r = await c.post("/v1/extract?format=video", headers=AUTH)
        assert _code(r) == (422, "format_unavailable")


async def test_a_body_over_the_bound_is_too_large_before_or_while_it_is_read(work: Path) -> None:
    async with _client(work, max_bytes=2000) as c:
        r = await c.post("/v1/extract?format=audio", content=b"x" * 2001, headers=AUTH)
        assert _code(r) == (422, "too_large")
        assert _left(work) == []

        async def chunked() -> AsyncIterator[bytes]:
            for _ in range(10):
                yield b"x" * 500

        r = await c.post("/v1/extract?format=audio", content=chunked(), headers=AUTH)
        assert _code(r) == (422, "too_large")
    assert _left(work) == []


async def test_a_transcript_comes_back_in_the_upload_form_with_speakers_and_times(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.domain import transcript_upload

    _model(tmp_path, monkeypatch)
    r = await _post(work, CLIP)
    assert r.status_code == 200, r.text
    doc = r.json()
    assert (doc["format"], doc["parser"], doc["blocks"]) == ("audio", "loom-transcriber", [])
    assert doc["coverage"]["unit"] == "seconds" and doc["coverage"]["total"] == 60
    assert doc["coverage"]["lost"] == []
    assert doc["options"] == {"language": "auto", "diarize": True}
    upload = transcript_upload.parse_transcript_json(json.dumps(doc["transcript"]).encode())
    assert [(t.speaker, t.text) for t in upload.turns] == [
        ("Speaker 1", "Good morning."),
        ("Speaker 2", "Hello there."),
    ]
    assert [w.start for w in upload.turns[1].words] == [10.5, 11.0]
    assert _left(work) == []


async def test_a_video_is_transcribed_from_its_audio_and_says_its_pictures_are_lost(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _model(tmp_path, monkeypatch)
    r = await _post(work, MEDIA / "talk_with_frames.mp4", fmt="video", diarize="false")
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["blocks"] == [] and doc["coverage"]["total"] == 60
    assert doc["coverage"]["lost"] == ["speakers", "visual"]
    assert {t["speaker"] for t in doc["transcript"]["turns"]} == {""}


@pytest.mark.parametrize(
    ("media", "params", "code"),
    [
        ("mislabelled.wav", {}, "format_mismatch"),
        ("truncated.m4a", {}, "corrupt"),
        (None, {"max_media_seconds": "30"}, "too_long"),
    ],
)
async def test_media_refused_before_the_model_never_starts_it(
    tmp_path: Path,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    media: str | None,
    params: dict[str, str],
    code: str,
) -> None:
    _model(tmp_path, monkeypatch, "sys.exit(99)")
    r = await _post(work, MEDIA / media if media else CLIP, **params)
    assert _code(r) == (422, code), r.text
    assert _left(work) == []


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ("return ModelOutput(0.4, (), (), ())", 422, "no_speech"),
        ("return ModelOutput(12.0, (Region(0.0, 12.0),), (), ())", 422, "no_speech"),
        ("sys.exit(model.child.EXIT_RESOURCE_LIMIT)", 422, "resource_limit"),
        ("raise MemoryError", 422, "resource_limit"),
        ("raise RuntimeError('std::bad_alloc')", 422, "resource_limit"),
        ("raise ValueError('the runtime failed')", 500, "extractor_error"),
        ("os.write(1, b'{not json'); sys.exit(0)", 500, "extractor_error"),
    ],
)
async def test_each_model_outcome_is_answered_and_leaves_the_work_directory_empty(
    tmp_path: Path,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    status: int,
    code: str,
) -> None:
    _model(tmp_path, monkeypatch, body)
    r = await _post(work, CLIP)
    assert _code(r) == (status, code), r.text
    assert _left(work) == []


async def test_a_model_answer_past_its_bound_is_the_transcriber_s_fault(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Still running when its answer passes the bound: it is stopped with SIGKILL for it.
    _model(tmp_path, monkeypatch, "os.write(1, b'x' * 4096); time.sleep(60)")
    monkeypatch.setattr(pipeline, "MAX_OUTPUT_BYTES", 1024)
    r = await _post(work, CLIP)
    assert _code(r) == (500, "extractor_error"), r.text
    assert _left(work) == []


async def test_music_with_no_speech_found_is_no_speech(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _model(tmp_path, monkeypatch, "return ModelOutput(0.0, (), (), ())")
    r = await _post(work, MEDIA / "music_10min.opus")
    assert _code(r) == (422, "no_speech")


async def test_a_job_past_its_deadline_is_a_timeout_and_its_children_are_killed(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _model(tmp_path, monkeypatch, "time.sleep(120)")
    pids = _spawned(monkeypatch)
    monkeypatch.setattr(pipeline, "DEADLINE_SLACK_S", -3.0)
    r = await _post(work, CLIP, deadline_factor="0.1")  # 6 s of media time less 3 s
    assert _code(r) == (503, "timeout")
    assert len(pids) == 3  # the deadline stopped a running model process
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)
    assert _left(work) == []


async def test_a_job_s_deadline_follows_the_decoded_length_past_a_shorter_declared_one(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A header that understates the audio (0.5 s declared of the clip's 60 s) gives
    a deadline of 3.5 s, which the model process outlasts; the 63 s of the decoded
    length do not end the job."""
    probed = pipeline._probe

    async def understated(config: service.Config, job: pipeline.Job) -> Probe:
        return replace(await probed(config, job), duration_s=0.5)

    monkeypatch.setattr(pipeline, "_probe", understated)
    monkeypatch.setattr(pipeline, "DEADLINE_SLACK_S", 3.0)
    _model(tmp_path, monkeypatch, "time.sleep(4)\n" + SPOKEN)
    r = await _post(work, CLIP)
    assert r.status_code == 200, r.text
    assert r.json()["coverage"]["total"] == 60
    assert _left(work) == []


async def test_a_second_call_while_the_slot_is_held_is_busy(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _model(tmp_path, monkeypatch)
    pids = _spawned(monkeypatch)
    async with _client(work) as c:
        first = asyncio.ensure_future(
            c.post("/v1/extract?format=audio", content=_bytes(CLIP), headers=AUTH)
        )
        for _ in range(600):
            if pids:
                break
            await asyncio.sleep(0.05)
        r = await c.post("/v1/extract?format=audio", content=b"x", headers=AUTH)
        assert _code(r) == (429, "busy") and r.headers["Retry-After"] == "30"
        assert (await first).status_code == 200
    assert _left(work) == []


_SCOPE = {
    "type": "http",
    "asgi": {"version": "3.0"},
    "http_version": "1.1",
    "method": "POST",
    "path": "/v1/extract",
    "raw_path": b"/v1/extract",
    "query_string": b"format=audio&name=a.opus",
    "headers": [(b"authorization", AUTH["Authorization"].encode())],
    "client": ("127.0.0.1", 1),
    "server": ("x", 80),
    "scheme": "http",
    "root_path": "",
}


async def test_a_caller_that_disconnects_has_every_child_of_its_job_stopped(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _model(tmp_path, monkeypatch, "time.sleep(120)")
    pids = _spawned(monkeypatch)
    app = _app(work)
    body = _bytes(CLIP)
    sent: list[dict[str, Any]] = []
    calls = 0

    async def receive() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": body, "more_body": False}
        for _ in range(1200):  # until the model process has started
            if len(pids) == 3:
                break
            await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await asyncio.wait_for(app(_SCOPE, receive, send), 120)
    assert len(pids) == 3 and sent[0]["status"] == 499
    for pid in pids:  # each child led its own process group
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)
    assert _left(work) == []


CONFINED = """
import ctypes
seen = []
try:
    os.fork()
    seen.append("fork:ran")
except PermissionError:
    seen.append("fork:refused")
done = []
t = threading.Thread(target=lambda: done.append(1))
t.start()
t.join()
seen.append(f"thread:{len(done)}")
pcm = os.readlink(f"/proc/self/fd/{fd}")
media = os.path.join(os.path.dirname(pcm), "media")
try:
    open(media, "rb").close()
    seen.append("media:read")
except PermissionError:
    seen.append("media:refused")
try:
    os.listdir(os.path.dirname(os.path.dirname(pcm)))
    seen.append("work:listed")
except PermissionError:
    seen.append("work:refused")
seen.append(f"as:{resource.getrlimit(resource.RLIMIT_AS)[0] >> 20}")
seen.append(f"arenas:{os.environ.get('MALLOC_ARENA_MAX')}")
seen.append(f"models:{os.path.isdir(request.models_dir)}")
death = ctypes.c_int()
ctypes.CDLL(None).prctl(2, ctypes.byref(death), 0, 0, 0)  # PR_GET_PDEATHSIG
seen.append(f"dies-with-service:{death.value}")
words = tuple(RawWord(s, 1.0 + i, 1.5 + i, True, -0.1) for i, s in enumerate(seen))
return ModelOutput(10.0, (Region(0.5, 12.0),), (), words)
"""


async def test_the_model_process_starts_threads_and_no_process_and_reads_no_job_file(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "models").mkdir()
    _model(tmp_path, monkeypatch, CONFINED)
    r = await _post(work, CLIP, diarize="false")
    assert r.status_code == 200, r.text
    (turn,) = r.json()["transcript"]["turns"]
    assert turn["text"].split() == [
        "fork:refused",
        "thread:1",
        "media:refused",
        "work:refused",
        "as:6144",
        "arenas:2",
        "models:True",
        "dies-with-service:9",
    ]


def test_a_child_whose_service_is_already_gone_exits_at_once() -> None:
    code = (
        "import os\n"
        "from loom_extractor import child\n"
        "child.die_with_parent(os.getpid())  # its own id: a parent it no longer has\n"
        "print(1)"
    )
    ran = subprocess.run(
        [sys.executable, "-c", code], env=service.child_env(), capture_output=True, check=False
    )
    assert (ran.returncode, ran.stdout) == (1, b"")


async def test_a_caller_that_disconnects_during_the_upload_is_gone_and_leaves_nothing(
    work: Path,
) -> None:
    app = _app(work)
    sent: list[dict[str, Any]] = []
    calls = 0

    async def receive() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": b"x" * 1000, "more_body": True}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await asyncio.wait_for(app(_SCOPE, receive, send), 30)
    assert sent[0]["status"] == 499
    assert json.loads(sent[1]["body"])["error"]["code"] == "client_gone"
    assert _left(work) == []


async def test_each_child_of_a_job_closes_the_private_directory(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _model(tmp_path, monkeypatch)
    limits: list[Any] = []
    _spawned(monkeypatch, limits)
    private = tmp_path / "private"
    async with _client(work, private_dir=str(private)) as c:
        r = await c.post("/v1/extract?format=audio", content=_bytes(CLIP), headers=AUTH)
    assert r.status_code == 200, r.text
    assert [(lim.get("mode"), lim["private_dir"]) for lim in limits] == [
        ("probe", str(private)),
        ("decode", str(private)),
        (None, str(private)),
    ]
    assert {lim["parent"] for lim in limits} == {os.getpid()}
