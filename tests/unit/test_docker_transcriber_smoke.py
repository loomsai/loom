"""The transcriber image's smoke check: how it runs the containers, with no
qualification record and with a test record mounted, what it asks and accepts, that it
removes each container it started, and that the docker smoke workflow builds the
image's `stt` target and runs it. Docker and the service are faked."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.gates import docker_transcriber_smoke as smoke

ROOT = Path(__file__).resolve().parents[2]
_TURNS = [
    {"speaker": "Speaker 1", "words": [{"text": "Hello", "start": 0.5}]},
    {"speaker": "Speaker 2", "words": [{"text": "Hi", "start": 2.0}]},
]


_RECORD = '{"record_version": 1}'
_BOTH = {f: {"speakers": True, "word_times": True} for f in ("audio", "video")}


class _Docker:
    """Docker, and which container runs: one started with a qualification record or not."""

    def __init__(self, left: str = "", unqualified: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.left = left
        self.record = False
        self.mounted = ""
        self.unqualified = unqualified or {}  # what it declares with no record

    def __call__(self, *args: str, check: bool = True) -> str:
        self.calls.append(args)
        if args[:2] == ("run", "--rm"):
            return _RECORD
        if args[:2] == ("run", "-d"):
            self.record = "-v" in args
            if self.record:
                self.mounted = Path(args[args.index("-v") + 1].split(":")[0]).read_text()
        if args[0] == "port":
            return "127.0.0.1:49153"
        if args[0] == "exec":
            return self.left
        return ""

    def declared(self, base: str, token: str) -> dict[str, Any]:
        return _BOTH if self.record else self.unqualified


def _answers(path: Path, **params: str) -> tuple[int, dict[str, Any]]:
    if "max_media_seconds" in params:
        return 422, {"error": {"code": "too_long"}}
    if path.name == "music_10min.opus":
        return 422, {"error": {"code": "no_speech"}}
    lost = ["visual"] if params["format"] == "video" else []
    return 200, {"transcript": {"turns": _TURNS}, "coverage": {"lost": lost}}


def _run(monkeypatch: pytest.MonkeyPatch, docker: _Docker) -> list[tuple[str, dict[str, str]]]:
    posted: list[tuple[str, dict[str, str]]] = []

    def post(base: str, token: str, path: Path, **params: str) -> tuple[int, dict[str, Any]]:
        assert base == "http://127.0.0.1:49153" and len(token) >= 16
        posted.append((path.name, params))
        if not docker.record:
            return 422, {"error": {"code": "format_unavailable"}}
        return _answers(path, **params)

    monkeypatch.setattr(smoke, "_docker", docker)
    monkeypatch.setattr(smoke, "_wait_healthy", lambda base, name: None)
    monkeypatch.setattr(smoke, "_declared", docker.declared)
    monkeypatch.setattr(smoke, "_post", post)
    monkeypatch.setattr(smoke.sys, "argv", ["smoke", "loom-transcriber:test"])
    smoke.main()
    return posted


def _confined(run: tuple[str, ...]) -> None:
    assert run[:2] == ("run", "-d") and run[-1] == "loom-transcriber:test"
    assert "--read-only" in run and ("--cap-drop", "ALL") == run[run.index("--cap-drop") :][:2]
    tmpfs = run[run.index("--tmpfs") + 1]
    assert tmpfs.startswith("/work:") and "uid=10001" in tmpfs and "mode=0700" in tmpfs


def test_the_smoke_runs_the_image_confined_and_checks_each_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker = _Docker()
    posted = _run(monkeypatch, docker)
    bare, made, run = (c for c in docker.calls if c[0] == "run")
    _confined(bare)
    assert "-v" not in bare and not any("QUALIFICATION" in a for a in bare)
    # The test record is made in the image, for its own build, with no network.
    assert made[:4] == ("run", "--rm", "--network", "none") and made[4] == "loom-transcriber:test"
    _confined(run)
    mount = run[run.index("-v") + 1]
    assert mount.endswith(f":{smoke.RECORD}:ro")
    assert f"LOOM_EXTRACTOR_STT_QUALIFICATION_FILE={smoke.RECORD}" in run
    assert docker.mounted == _RECORD + "\n"
    assert [name for name, _ in posted] == [
        "two_speakers_60s.opus",  # refused: nothing is declared without a record
        "two_speakers_60s.opus",
        "music_10min.opus",
        "two_speakers_60s.opus",
        "talk_with_frames.mp4",
    ]
    assert sum(1 for c in docker.calls if c[0] == "exec") == 4  # /work after each call
    names = [c[c.index("--name") + 1] for c in (bare, run)]
    assert [c for c in docker.calls if c[0] == "rm"] == [("rm", "-f", n) for n in names]
    assert docker.calls[-1] == ("rm", "-f", names[1])


def test_a_format_declared_with_no_record_fails_and_the_container_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker = _Docker(unqualified={"audio": {}})
    with pytest.raises(AssertionError, match="declared a format with no qualification record"):
        _run(monkeypatch, docker)
    assert docker.calls[-1][:2] == ("rm", "-f")
    assert sum(1 for c in docker.calls if c[:2] == ("run", "-d")) == 1


def test_a_call_that_leaves_a_file_in_work_fails_and_the_container_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker = _Docker(left="job-0123456789abcdef")
    with pytest.raises(SystemExit, match="/work holds what a call left"):
        _run(monkeypatch, docker)
    assert docker.calls[-1][:2] == ("rm", "-f")


def test_the_files_it_posts_are_in_the_repository() -> None:
    assert smoke.CLIP.is_file()
    for name in ("music_10min.opus", "talk_with_frames.mp4"):
        assert (smoke.MEDIA / name).is_file()


def test_the_docker_smoke_workflow_builds_the_stt_target_and_runs_the_smoke() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/docker-smoke.yml").read_text())["jobs"]
    steps = jobs["transcriber"]["steps"]
    (build,) = [s for s in steps if s.get("uses", "").startswith("docker/build-push")]
    assert build["with"]["file"] == "extractor/Dockerfile"
    assert build["with"]["target"] == "stt"
    tag = build["with"]["tags"]
    run = next(s["run"] for s in steps if "docker_transcriber_smoke.py" in s.get("run", ""))
    assert run.endswith(f"docker_transcriber_smoke.py {tag}")
    assert any(s.get("with", {}).get("image-ref") == tag for s in steps)
