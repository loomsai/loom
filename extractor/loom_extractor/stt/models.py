"""The model files each transcriber profile runs, pinned by URL and sha256.

The `stt-models` image stage fetches them (`python -m loom_extractor.stt.models
fetch cpu --dest /models`); the service never fetches, and refuses to start when a
file is missing or differs from its pin (`verify`). Each URL names an immutable
file: one at a pinned repository revision.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import urllib.request
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class Pinned:
    url: str
    sha256: str


_HUB = "https://huggingface.co"
_ASR = (
    f"{_HUB}/istupakov/parakeet-tdt-0.6b-v3-onnx/resolve/12905fe4f1766394867ef901b8ef4673a1f4fe2b"
)
_SEGMENTATION = (
    f"{_HUB}/csukuangfj/sherpa-onnx-pyannote-segmentation-3-0/resolve/"
    "9403a6902bb58e3d5ae8c7e77c3422de279db2e0"
)
_EMBEDDING = (
    f"{_HUB}/csukuangfj/speaker-embedding-models/resolve/7829dca2f727a909e19d85983779c16db91a8f98"
)
_VAD = (
    "https://raw.githubusercontent.com/snakers4/silero-vad/63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01"
)
# Relative path under the models directory -> pin. Licences: THIRD_PARTY_NOTICES.
PINS: dict[str, dict[str, Pinned]] = {
    "cpu": {
        "asr/encoder-model.int8.onnx": Pinned(
            f"{_ASR}/encoder-model.int8.onnx",
            "e8d4ad9e39f32d3fa75d7b688bd125fb9e4e471f84ef633254d8407982c80642",
        ),
        "asr/decoder_joint-model.int8.onnx": Pinned(
            f"{_ASR}/decoder_joint-model.int8.onnx",
            "f47653b884df8e3ff8fb8153140398c2e3cbc76ef90d1265e2051041e6822c2c",
        ),
        "asr/vocab.txt": Pinned(
            f"{_ASR}/vocab.txt", "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d"
        ),
        "asr/config.json": Pinned(
            f"{_ASR}/config.json",
            "eaab520009b972fb278a2ecdadb80661031aac7d14cda8b23b6a89eefe1ddd1c",
        ),
        "diarize/segmentation.onnx": Pinned(
            f"{_SEGMENTATION}/model.onnx",
            "220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079",
        ),
        "diarize/embedding.onnx": Pinned(
            f"{_EMBEDDING}/wespeaker_en_voxceleb_resnet34_LM.onnx",
            "ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b",
        ),
        "vad/vad.onnx": Pinned(
            f"{_VAD}/src/silero_vad/data/silero_vad.onnx",
            "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31",
        ),
    }
}
# The recognition package computes the model's input features itself, so its version is
# part of what a profile runs.
_RECOGNIZER_PACKAGE = "onnx-asr"


def pins_sha256(profile: str) -> str:
    """One digest of what `profile` runs: each pinned file's path and sha256, and the
    recognition package's version."""
    lines = sorted(f"{path} {pin.sha256}\n" for path, pin in PINS[profile].items())
    lines.append(f"{_RECOGNIZER_PACKAGE} {metadata.version(_RECOGNIZER_PACKAGE)}\n")
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def verify(models_dir: Path, profile: str) -> None:
    """SystemExit naming the first pinned file that is missing or differs."""
    for path, pin in sorted(PINS[profile].items()):
        file = models_dir / path
        if not file.is_file():
            raise SystemExit(f"the transcriber's model file {file} is missing")
        if _sha256(file) != pin.sha256:
            raise SystemExit(f"the transcriber's model file {file} differs from its pin")


def fetch(profile: str, dest: Path) -> None:
    """Each pinned file of `profile` into `dest`, streamed and checked, written to
    `<name>.part` and renamed once its sha256 matches."""
    for path, pin in sorted(PINS[profile].items()):
        file = dest / path
        file.parent.mkdir(parents=True, exist_ok=True)
        part = file.with_name(file.name + ".part")
        digest = hashlib.sha256()
        with urllib.request.urlopen(pin.url, timeout=60) as r, part.open("wb") as out:
            while chunk := r.read(_CHUNK):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != pin.sha256:
            part.unlink()
            raise SystemExit(f"{pin.url} does not match its pin")
        os.replace(part, file)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m loom_extractor.stt.models")
    parser.add_argument("command", choices=["fetch", "verify"])
    parser.add_argument("profile", choices=sorted(PINS))
    parser.add_argument("--dest", type=Path, default=Path("/models"))
    args = parser.parse_args()
    if args.command == "fetch":
        fetch(args.profile, args.dest)
    else:
        verify(args.dest, args.profile)
    print(pins_sha256(args.profile))


if __name__ == "__main__":
    main()
