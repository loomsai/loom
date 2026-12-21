#!/usr/bin/env python3
"""Smoke the transcriber image (`extractor/Dockerfile`, target `stt`) on its real models:

    python scripts/gates/docker_transcriber_smoke.py loom-transcriber:docker-smoke

It runs the image with a read-only root filesystem, a tmpfs at /work, every capability
dropped and Docker's default seccomp profile. Started with no qualification record, it
must declare no format. Started with a test record for the image's build, mounted as
the operator's file, it must declare both formats; then it waits for /healthz, which
answers once the startup check has transcribed the bundled clip, posts the media
fixtures and checks each answer and that /work is empty after it. The test record
passes every floor so that the declared path runs whether or not a measured record is
committed; it measures nothing. Stdlib only; each container it started is removed on
exit.
"""

from __future__ import annotations

import argparse
import json
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CLIP = ROOT / "extractor" / "loom_extractor" / "stt" / "fixtures" / "two_speakers_60s.opus"
MEDIA = ROOT / "tests" / "fixtures" / "media"
START_S = 900  # the startup check loads every model and transcribes a minute of speech
CALL_S = 900
QUALIFICATION, RECORD = "LOOM_EXTRACTOR_STT_QUALIFICATION_FILE", "/etc/loom/qualification.json"
# Run in the image: a record of its build whose every row clears its floor.
_TEST_RECORD = """import sys
from loom_extractor.stt import qualify
from loom_extractor.stt.config import SttConfig
n = qualify.MIN_RECORDINGS
rows = tuple(
    qualify.Measure(*key, value=1.0, lb=1.0, ub=1.0, n=n, clusters=n, withheld="",
                    matched_share=1.0 if key in qualify.REQUIRES["word_times"] else None,
                    verdict="pass")
    for key in qualify.FLOORS
)
record = qualify.Record(
    record_version=qualify.RECORD_VERSION, **qualify.build(SttConfig()),
    held_out=qualify.HeldOut("0" * 64, (), n, 0.0, {}), regression_sha256="0" * 64,
    measures=rows, rtf=qualify.Rtf("test", 0, 0, 0.0), failed=0,
)
sys.stdout.buffer.write(record.to_json())
"""


def _docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], check=check, capture_output=True, text=True)
    return done.stdout.strip()


def _wait_healthy(base: str, name: str) -> None:
    deadline = time.monotonic() + START_S
    while time.monotonic() < deadline:
        if _docker("inspect", "-f", "{{.State.Running}}", name) != "true":
            raise SystemExit(f"the transcriber stopped:\n{_docker('logs', name)}")
        try:
            with urllib.request.urlopen(f"{base}/healthz", timeout=5) as r:
                if r.status == 200:
                    return
        except OSError:
            pass
        time.sleep(5)
    raise SystemExit(f"the transcriber was not healthy in {START_S} s:\n{_docker('logs', name)}")


def _declared(base: str, token: str) -> dict[str, dict[str, Any]]:
    req = urllib.request.Request(
        f"{base}/v1/capabilities", headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return {f["format"]: f["media"] for f in json.loads(r.read())["formats"]}


def _post(base: str, token: str, path: Path, **params: str) -> tuple[int, dict[str, Any]]:
    query = urllib.parse.urlencode({"name": path.name, **params})
    req = urllib.request.Request(
        f"{base}/v1/extract?{query}",
        data=path.read_bytes(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=CALL_S) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _work_is_empty(name: str) -> None:
    left = _docker("exec", name, "ls", "-A", "/work")
    if left:
        raise SystemExit(f"/work holds what a call left: {left}")


def _start(name: str, image: str, token: str, *args: str) -> str:
    """The URL of a transcriber container `name` of `image`, `args` before the image."""
    _docker(
        "run", "-d", "--name", name, "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--tmpfs", "/work:rw,nosuid,nodev,noexec,size=2g,uid=10001,gid=10001,mode=0700",
        "-e", f"LOOM_EXTRACTOR_TOKEN={token}", "-p", "127.0.0.1::8790", *args, image,
    )  # fmt: skip
    port = _docker("port", name, "8790/tcp").splitlines()[0].rsplit(":", 1)[1]
    return f"http://127.0.0.1:{port}"


def _without_a_record(image: str, token: str) -> None:
    name = f"loom-transcriber-smoke-{secrets.token_hex(4)}"
    try:
        base = _start(name, image, token)
        _wait_healthy(base, name)
        assert _declared(base, token) == {}, "declared a format with no qualification record"
        status, doc = _post(base, token, CLIP, format="audio")
        assert (status, doc["error"]["code"]) == (422, "format_unavailable"), doc
        print("transcriber: with no qualification record it declares no format")
    finally:
        _docker("rm", "-f", name, check=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    image = parser.parse_args().image
    token = secrets.token_urlsafe(24)
    _without_a_record(image, token)
    record = _docker("run", "--rm", "--network", "none", image, "python", "-c", _TEST_RECORD)
    name = f"loom-transcriber-smoke-{secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "qualification.json"
        path.write_text(record + "\n")
        path.chmod(0o644)  # read by the service's own user
        try:
            mount = ("-v", f"{path}:{RECORD}:ro")
            base = _start(name, image, token, *mount, "-e", f"{QUALIFICATION}={RECORD}")
            _wait_healthy(base, name)
            print("transcriber: healthy, the startup check passed")
            _transcribe_fixtures(base, token, name)
        finally:
            _docker("rm", "-f", name, check=False)


def _transcribe_fixtures(base: str, token: str, name: str) -> None:
    declared = _declared(base, token)
    assert sorted(declared) == ["audio", "video"], declared
    assert all(m["speakers"] and m["word_times"] for m in declared.values()), declared

    status, doc = _post(base, token, CLIP, format="audio")
    assert status == 200, doc
    turns = doc["transcript"]["turns"]
    labels = {t["speaker"] for t in turns if t["speaker"]}
    assert len(labels) >= 2, labels
    assert all(w["start"] is not None for t in turns for w in t["words"]), turns
    _work_is_empty(name)
    print(f"transcriber: the dialogue came back in {len(turns)} turns of {len(labels)} speakers")

    status, doc = _post(base, token, MEDIA / "music_10min.opus", format="audio")
    assert (status, doc["error"]["code"]) == (422, "no_speech"), doc
    _work_is_empty(name)

    status, doc = _post(base, token, CLIP, format="audio", max_media_seconds="30")
    assert (status, doc["error"]["code"]) == (422, "too_long"), doc
    _work_is_empty(name)

    status, doc = _post(base, token, MEDIA / "talk_with_frames.mp4", format="video")
    assert status == 200, doc
    assert "visual" in doc["coverage"]["lost"], doc["coverage"]
    _work_is_empty(name)
    print("transcriber: music is no_speech, a long clip too_long, a video's pictures lost")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(f"{' '.join(e.cmd)} failed: {e.stderr}")
