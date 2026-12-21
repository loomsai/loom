"""The transcriber's start: its settings, its model files against their pins, the
working directory a stopped process left, the kernel it needs, and the check that
stops the start when the bundled clip does not come back with each declared
capability. The clip's transcription is a stub here; the image smoke check runs it
on the real models."""

from __future__ import annotations

import copy
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from loom_extractor import __main__ as entry
from loom_extractor import child, service
from loom_extractor.service import Refused
from loom_extractor.stt import models, pipeline, qualify, startup
from loom_extractor.stt.config import SttConfig
from loom_extractor.stt.profiles import declared_by_profile
from tests.fixtures import transcriber_records as records

TOKEN = "t" * 24


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        "LOOM_EXTRACTOR_TOKEN": TOKEN,
        "LOOM_EXTRACTOR_STT": "on",
        "LOOM_EXTRACTOR_STT_MODELS_DIR": str(tmp_path / "models"),
        "LOOM_EXTRACTOR_STT_WORK_DIR": str(tmp_path / "work"),
    }


def test_the_transcriber_is_off_unless_turned_on(tmp_path: Path) -> None:
    assert service.Config.from_env({"LOOM_EXTRACTOR_TOKEN": TOKEN}).stt is None
    assert service.Config.from_env(_env(tmp_path) | {"LOOM_EXTRACTOR_STT": "off"}).stt is None
    stt = service.Config.from_env(_env(tmp_path)).stt
    assert stt == SttConfig(models_dir=tmp_path / "models", work_dir=tmp_path / "work")
    assert (stt.profile, stt.backend, stt.threads, stt.max_media_seconds) == (
        "cpu",
        "local",
        4,
        7200,
    )
    assert stt.model_memory_mb == 6144


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"STT": "yes"}, "LOOM_EXTRACTOR_STT must be on or off"),
        ({"STT_PROFILE": "gpu"}, "LOOM_EXTRACTOR_STT_PROFILE must be one of: cpu"),
        ({"STT_BACKEND": "remote"}, "LOOM_EXTRACTOR_STT_BACKEND must be local"),
        ({"STT_WORK_DIR": "work"}, "must be absolute paths"),
        ({"STT_MODELS_DIR": "models"}, "must be absolute paths"),
        ({"STT_QUALIFICATION_FILE": "cpu.json"}, "QUALIFICATION_FILE must be an absolute path"),
        ({"STT_THREADS": "0"}, "LOOM_EXTRACTOR_STT_THREADS must be 1 to 64"),
        ({"STT_THREADS": "65"}, "LOOM_EXTRACTOR_STT_THREADS must be 1 to 64"),
        ({"STT_THREADS": "four"}, "LOOM_EXTRACTOR_STT_THREADS must be a whole number"),
        (
            {"STT_MAX_MEDIA_SECONDS": "59"},
            "MAX_MEDIA_SECONDS must be 60 to 10800 on the cpu profile: speaker clustering "
            "memory grows with the square of the length",
        ),
        ({"STT_MAX_MEDIA_SECONDS": "10801"}, "MAX_MEDIA_SECONDS must be 60 to 10800"),
        ({"STT_MAX_BYTES": "1024"}, "STT_MAX_BYTES must be 1048576 to 17179869184"),
        ({"STT_MODEL_MEMORY_MB": "4096"}, "MODEL_MEMORY_MB must be at least 6144 for"),
        (
            {"STT_MAX_MEDIA_SECONDS": "10800"},
            "MODEL_MEMORY_MB must be at least 8192 for LOOM_EXTRACTOR_STT_MAX_MEDIA_SECONDS 10800",
        ),
    ],
)
def test_a_setting_out_of_its_bound_refuses_the_start(
    tmp_path: Path, settings: dict[str, str], message: str
) -> None:
    env = _env(tmp_path) | {f"LOOM_EXTRACTOR_{k}": v for k, v in settings.items()}
    with pytest.raises(SystemExit, match=message):
        service.Config.from_env(env)


def _pinned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A models directory holding two files, pinned as they are."""
    import hashlib

    root = tmp_path / "models"
    (root / "asr").mkdir(parents=True)
    pins = {}
    for path, data in (("asr/model.onnx", b"weights"), ("vad.onnx", b"frames")):
        (root / path).write_bytes(data)
        pins[path] = models.Pinned("https://example.com/" + path, hashlib.sha256(data).hexdigest())
    monkeypatch.setitem(models.PINS, "cpu", pins)
    return root


def test_a_model_file_that_is_missing_or_changed_refuses_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _pinned(tmp_path, monkeypatch)
    models.verify(root, "cpu")
    (root / "vad.onnx").write_bytes(b"framez")
    with pytest.raises(SystemExit, match=r"vad.onnx differs from its pin"):
        models.verify(root, "cpu")
    (root / "asr" / "model.onnx").unlink()
    with pytest.raises(SystemExit, match=r"model.onnx is missing"):
        models.verify(root, "cpu")


def test_the_pins_digest_changes_with_any_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    before = models.pins_sha256("cpu")
    assert before == models.pins_sha256("cpu")
    first = sorted(models.PINS["cpu"])[0]
    changed = dict(models.PINS["cpu"])
    changed[first] = models.Pinned(changed[first].url, "0" * 64)
    monkeypatch.setitem(models.PINS, "cpu", changed)
    assert models.pins_sha256("cpu") != before


def test_the_sweep_removes_what_a_stopped_process_left_and_nothing_else(tmp_path: Path) -> None:
    (tmp_path / "job-0123").mkdir()
    (tmp_path / "job-0123" / "media").write_bytes(b"x")
    (tmp_path / "job-4567").write_bytes(b"x")
    (tmp_path / "keep").write_bytes(b"x")
    startup.sweep(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep"]
    (tmp_path / "job-x").symlink_to(tmp_path / "keep")
    with pytest.raises(SystemExit, match="holds a symbolic link, job-x"):
        startup.sweep(tmp_path)
    assert (tmp_path / "keep").exists()
    with pytest.raises(SystemExit, match="is not a directory"):
        startup.sweep(tmp_path / "missing")


def test_a_work_directory_it_cannot_write_refuses_the_start(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root writes a read-only directory")
    tmp_path.chmod(0o500)
    try:
        with pytest.raises(SystemExit, match="is not writable"):
            startup.sweep(tmp_path)
    finally:
        tmp_path.chmod(0o700)


def test_a_machine_without_landlock_or_linux_refuses_the_transcriber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = service.Config.from_env(_env(tmp_path))
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    with pytest.raises(SystemExit, match="needs Linux with Landlock and seccomp: this is darwin"):
        entry.refuse_unconfinable_stt(config)
    monkeypatch.setattr(entry.sys, "platform", "linux")
    monkeypatch.setattr(entry, "landlock_abi", lambda: 0)
    with pytest.raises(SystemExit, match="the kernel has no Landlock"):
        entry.refuse_unconfinable_stt(config)


@pytest.mark.parametrize(
    ("work", "named"),
    [
        ("models/work", r"WORK_DIR \(.*/models/work\) overlaps .*/models, which a job's children"),
        ("", r"WORK_DIR \(.*\) overlaps .*/models, which a job's children read"),
        ("/etc/loom-work", r"WORK_DIR \(/etc/loom-work\) overlaps /etc, which a job's children"),
    ],
)
def test_a_work_directory_a_child_could_read_refuses_the_transcriber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, work: str, named: str
) -> None:
    """Landlock only allows: a work directory at, above or under a directory a job's
    children read (the models, the system's, Python's) would hold its media open to them."""
    monkeypatch.setattr(entry.sys, "platform", "linux")
    monkeypatch.setattr(entry, "landlock_abi", lambda: 1)
    monkeypatch.setattr(entry, "socket_filter", lambda machine: (0, ()))
    env = _env(tmp_path) | {"LOOM_EXTRACTOR_STT_WORK_DIR": str(tmp_path / work)}
    with pytest.raises(SystemExit, match=named):
        entry.refuse_unconfinable_stt(service.Config.from_env(env))


def test_a_private_directory_inside_the_models_one_refuses_the_transcriber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(entry.sys, "platform", "linux")
    monkeypatch.setattr(entry, "landlock_abi", lambda: 1)
    monkeypatch.setattr(entry, "socket_filter", lambda machine: (0, ()))
    env = _env(tmp_path) | {"LOOM_EXTRACTOR_PRIVATE_DIR": str(tmp_path / "models" / "mine")}
    with pytest.raises(SystemExit, match="lies inside LOOM_EXTRACTOR_STT_MODELS_DIR"):
        entry.refuse_unconfinable_stt(service.Config.from_env(env))


@pytest.mark.parametrize("home", ["models", "models/user"])
def test_a_models_directory_at_or_above_the_home_directory_refuses_the_transcriber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: str
) -> None:
    """The model process reads the models directory: at or above the home directory,
    it would read all of it, which `child.read_roots` keeps closed."""
    monkeypatch.setattr(entry.sys, "platform", "linux")
    monkeypatch.setattr(entry, "landlock_abi", lambda: 1)
    monkeypatch.setattr(entry, "socket_filter", lambda machine: (0, ()))
    monkeypatch.setattr(entry, "home_dir", lambda: os.path.realpath(tmp_path / home))
    with pytest.raises(SystemExit, match=r"MODELS_DIR \(.*/models\) is or holds the home"):
        entry.refuse_unconfinable_stt(service.Config.from_env(_env(tmp_path)))


@pytest.mark.skipif(sys.platform != "linux", reason="Landlock and seccomp are Linux's")
def test_a_child_confined_as_the_model_process_starts_threads_and_no_process(
    tmp_path: Path,
) -> None:
    if child.landlock_abi() < 1:
        pytest.skip("this kernel has no Landlock")
    (tmp_path / "models").mkdir()
    entry.refuse_unconfinable_stt(service.Config.from_env(_env(tmp_path)))


def _reference_turns() -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = json.loads(startup.REFERENCE.read_text())["turns"]
    for t in turns:
        for i, w in enumerate(t["words"]):
            w["confidence"] = 0.5 + (i % 5) / 10
        t["confidence"] = 0.7
    return turns


def _check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[list[dict[str, Any]]], None] = lambda turns: None,
    *,
    seconds: float = 60.0,
) -> None:
    turns = _reference_turns()
    change(turns)
    artifact = json.dumps({"transcript": {"turns": turns}}).encode()

    async def transcribed(*args: object) -> pipeline.Transcribed:
        return pipeline.Transcribed(artifact, seconds, 40.0, 2, 300)

    monkeypatch.setattr(startup, "_transcribe", transcribed)
    config = service.Config.from_env(_env(tmp_path))
    assert config.stt is not None
    startup.check_capabilities(config, declared_by_profile(config.stt))


def test_the_bundled_clip_as_its_reference_passes_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _check(tmp_path, monkeypatch)


def _one_speaker(turns: list[dict[str, Any]]) -> None:
    for t in turns:
        t["speaker"] = "Speaker 1"


def _late_words(turns: list[dict[str, Any]]) -> None:
    for t in turns:
        t["words"].reverse()


def _unscored(turns: list[dict[str, Any]]) -> None:
    for t in turns:
        for w in t["words"]:
            w["confidence"] = None


def _untimed(turns: list[dict[str, Any]]) -> None:
    turns[0]["words"][0]["start"] = None


def _shifted(turns: list[dict[str, Any]]) -> None:
    for t in turns:
        t["start"], t["end"] = t["start"] + 2, t["end"] + 2
        for w in t["words"]:
            w["start"] += 2


def _other_words(turns: list[dict[str, Any]]) -> None:
    for t in turns:
        t["text"] = " ".join("lorem" for _ in t["text"].split())


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (_one_speaker, "speakers is declared but the bundled clip gave 1 speaker label$"),
        (_late_words, "word_times is declared but word times run out of order"),
        (_untimed, "word_times is declared but a word of the bundled clip has no time"),
        (_shifted, "word_times is declared but word times are off the reference"),
        (_unscored, "word_confidence is declared but the words are not each scored"),
        (_other_words, "the bundled clip's words are too far from its reference"),
    ],
)
def test_a_declared_capability_the_bundled_clip_does_not_deliver_stops_the_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[list[dict[str, Any]]], None],
    named: str,
) -> None:
    with pytest.raises(SystemExit, match=named):
        _check(tmp_path, monkeypatch, change)


def test_a_clip_decoded_to_another_length_stops_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(SystemExit, match="decoded to 30.0 s, not 60 s"):
        _check(tmp_path, monkeypatch, seconds=30.0)


def test_a_refused_clip_stops_the_start_with_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*args: object) -> pipeline.Transcribed:
        raise Refused("resource_limit", "the model reached its CPU or memory limit")

    monkeypatch.setattr(startup, "_transcribe", refused)
    config = service.Config.from_env(_env(tmp_path))
    assert config.stt is not None
    with pytest.raises(SystemExit, match="the bundled clip was refused: resource_limit"):
        startup.check_capabilities(config, declared_by_profile(config.stt))


def _starting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: bytes | None) -> None:
    """The process environment of a start past its kernel and model checks, with
    `record` as the operator's qualification file when given."""
    (tmp_path / "work").mkdir()
    env = _env(tmp_path)
    if record is not None:
        (tmp_path / "cpu.json").write_bytes(record)
        env["LOOM_EXTRACTOR_STT_QUALIFICATION_FILE"] = str(tmp_path / "cpu.json")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for name in ("refuse_root", "refuse_unfiltered_machine", "no_new_privileges", "no_dump"):
        monkeypatch.setattr(entry, name, lambda: None)
    monkeypatch.setattr(entry, "refuse_unconfinable_stt", lambda config: None)
    monkeypatch.setattr(models, "verify", lambda root, profile: None)


def test_a_failed_check_exits_with_the_refused_start_status_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _starting(tmp_path, monkeypatch, records.passing().to_json())
    turns = _reference_turns()
    _one_speaker(turns)
    artifact = json.dumps({"transcript": {"turns": copy.deepcopy(turns)}}).encode()

    async def transcribed(*args: object) -> pipeline.Transcribed:
        return pipeline.Transcribed(artifact, 60.0, 40.0, 1, 300)

    monkeypatch.setattr(startup, "_transcribe", transcribed)
    with pytest.raises(SystemExit) as stopped:
        entry.main()
    assert stopped.value.code == entry.EXIT_REFUSED_TO_START == 78
    assert "speakers is declared" in capsys.readouterr().err


def test_with_no_qualification_record_it_declares_nothing_and_skips_the_clip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _starting(tmp_path, monkeypatch, None)
    monkeypatch.setattr(qualify, "RECORD_DIR", tmp_path / "none")

    async def never(*args: object) -> pipeline.Transcribed:
        raise AssertionError("the clip ran with nothing declared")

    monkeypatch.setattr(startup, "_transcribe", never)
    config, declared = entry._start()
    assert declared is not None and dict(declared.formats) == {}


_SPEAKERS = ("audio", "with speakers", "speaker accuracy")


@pytest.mark.parametrize(
    ("record", "named"),
    [
        (None, "the qualification record .*/missing.json does not exist"),
        (b"{}", "is not valid: the record must be an object of exactly: backend, failed"),
        (b"[", "is not valid: Expecting value"),
        (records.passing().to_json().replace(b'"failed": 0', b'"failed": -1'), "failed must be"),
        (records.passing().to_json().replace(b'"value": 0.5', b'"value": NaN'), "rtf.value must"),
        (
            records.passing().to_json().replace(b'"record_version": 1', b'"record_version": 2'),
            "record_version must be 1",
        ),
        (
            records.passing().to_json().replace(b'"seconds": 3600.0', b'"seconds": 1' + b"0" * 400),
            "held_out.seconds must be a finite number",
        ),
        (
            records.with_row(records.passing(), _SPEAKERS, value=0.5).to_json(),
            r"measures\[1\] must have lb <= value <= ub",
        ),
        (
            records.with_row(records.passing(), _SPEAKERS, ub=0.5).to_json(),
            r"measures\[1\] must have lb <= value <= ub",
        ),
        (
            records.with_row(records.passing(), qualify.WORD_TIMES, matched_share=None).to_json(),
            r"measures\[3\].matched_share must be a share on the word-time row",
        ),
        (
            records.with_row(records.passing(), _SPEAKERS, matched_share=0.9).to_json(),
            r"measures\[1\].matched_share must be a share on the word-time row, else null",
        ),
    ],
)
def test_an_operator_record_that_is_missing_or_invalid_refuses_the_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    record: bytes | None,
    named: str,
) -> None:
    _starting(tmp_path, monkeypatch, record)
    if record is None:
        monkeypatch.setenv("LOOM_EXTRACTOR_STT_QUALIFICATION_FILE", str(tmp_path / "missing.json"))
    with pytest.raises(SystemExit) as stopped:
        entry.main()
    assert stopped.value.code == entry.EXIT_REFUSED_TO_START
    assert re.search(named, capsys.readouterr().err)


def test_a_record_that_qualifies_video_alone_checks_the_clip_as_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = records.with_row(
        records.passing(), ("audio", "clean long-form", "word accuracy"), lb=0.5, value=0.6
    )
    _starting(tmp_path, monkeypatch, record.to_json())
    turns = _reference_turns()
    artifact = json.dumps({"transcript": {"turns": turns}}).encode()
    ran: list[str] = []

    async def transcribed(config: object, fmt: str, *args: object) -> pipeline.Transcribed:
        ran.append(fmt)
        return pipeline.Transcribed(artifact, 60.0, 40.0, 2, 300)

    monkeypatch.setattr(startup, "_transcribe", transcribed)
    _, declared = entry._start()
    assert declared is not None and list(declared.formats) == ["video"]
    assert ran == ["video"]
