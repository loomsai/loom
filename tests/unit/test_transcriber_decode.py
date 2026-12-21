"""The transcriber's decode child on the media fixtures (tests/fixtures/media,
README.md there): the signatures it opens, the decoders it allows, the PCM it
writes, and the limits it runs under, read inside the child."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
from pathlib import Path

import pytest

from loom_extractor import service
from loom_extractor.stt import decode, pipeline, startup

MEDIA = Path(__file__).resolve().parents[1] / "fixtures" / "media"
CLIP = startup.CLIP
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the transcriber is Linux's")


def _open(path: Path) -> int:
    return os.open(path, os.O_RDONLY)


@pytest.mark.parametrize(
    ("head", "kind"),
    [
        (b"ID3\x04\x00", "mp3"),
        (b"\xff\xfb\x90\x00", "mp3"),
        (b"\xff\xf1\x50\x80", "aac"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", "wav"),
        (b"fLaC\x00\x00\x00\x22", "flac"),
        (b"OggS\x00\x02", "ogg"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86", "matroska"),
        (b"\x00\x00\x00\x20ftypisom", "mp4"),
        (b"A text file named as a WAV recording.\n", None),
        (b"%PDF-1.7\n", None),
        (b"", None),
        (b"\xff\xe0", None),  # a sync word with no layer
    ],
)
def test_a_body_opens_only_with_the_demuxer_its_signature_names(
    head: bytes, kind: str | None
) -> None:
    assert decode.sniff(head) == kind


def test_the_fixture_files_sniff_as_their_containers() -> None:
    for name, kind in (
        ("talk_with_frames.mp4", "mp4"),
        ("truncated.m4a", "mp4"),
        ("music_10min.opus", "ogg"),
        ("mislabelled.wav", None),
    ):
        assert decode.sniff((MEDIA / name).read_bytes()[:64]) == kind, name
    assert decode.sniff(CLIP.read_bytes()[:64]) == "ogg"


def test_a_video_stream_opens_no_decoder() -> None:
    import av

    fd = _open(MEDIA / "talk_with_frames.mp4")
    try:
        container, kind = decode.open_container(fd)
        with container:
            assert kind == "mp4" and container.streams.video
            with pytest.raises((av.FFmpegError, ValueError)):
                next(container.decode(video=0))
    finally:
        os.close(fd)


def test_the_probe_reads_streams_and_length_and_skips_pictures() -> None:
    fd = _open(MEDIA / "talk_with_frames.mp4")
    try:
        probe = decode.probe(fd)
    finally:
        os.close(fd)
    assert probe == decode.Probe("mp4", 60.0, 1, "aac", 1)
    fd = _open(CLIP)
    try:
        clip = decode.probe(fd)
    finally:
        os.close(fd)
    assert (clip.container, clip.audio_decoder, clip.video_streams) == ("ogg", "opus", 0)
    assert clip.duration_s == pytest.approx(60.0, abs=0.05)


def test_the_pcm_is_mono_16khz_for_the_whole_length_on_one_decoder_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[object] = []
    real = decode.open_container

    def recording(fd: int) -> tuple[object, str]:
        container, kind = real(fd)
        opened.append(container.streams.audio[0].codec_context)
        return container, kind

    monkeypatch.setattr(decode, "open_container", recording)
    out = io.BytesIO()
    fd = _open(MEDIA / "talk_with_frames.mp4")
    try:
        stats = decode.decode(fd, out, max_samples=120 * 16_000)
    finally:
        os.close(fd)
    assert stats.streams_decoded == (1,)
    assert len(out.getvalue()) == stats.samples * 2
    assert abs(stats.samples - 60 * 16_000) <= 1024  # one frame
    (ctx,) = opened
    assert ctx.thread_count == 1  # type: ignore[attr-defined]


def test_audio_past_its_bound_is_too_long_and_a_cut_file_is_corrupt() -> None:
    fd = _open(CLIP)
    try:
        with pytest.raises(decode.Refused) as refused:
            decode.decode(fd, io.BytesIO(), max_samples=10 * 16_000)
    finally:
        os.close(fd)
    assert refused.value.code == "too_long"
    fd = _open(MEDIA / "truncated.m4a")
    try:
        with pytest.raises(decode.Refused) as refused:
            decode.probe(fd)
    finally:
        os.close(fd)
    assert refused.value.code == "corrupt"


def _child_run(path: Path, limits: dict[str, object], tmp_path: Path) -> pipeline._Ended:
    async def run() -> pipeline._Ended:
        fd = _open(path)
        try:
            return await pipeline._run(
                pipeline._DECODE_MODULE, limits, fd, stdout=tmp_path / "pcm", stdout_cap=1 << 30
            )
        finally:
            os.close(fd)

    return asyncio.run(run())


def test_the_decode_child_runs_under_its_limits_and_decodes_the_audio_stream_alone(
    tmp_path: Path,
) -> None:
    from loom_extractor import child

    if child.landlock_abi() < 1:
        pytest.skip("this kernel has no Landlock")
    limits = {"mode": "decode", "memory_bytes": 768 << 20, "cpu_s": 63, "private_dir": ""}
    limits["max_samples"] = 16_000 * 90
    ended = _child_run(MEDIA / "talk_with_frames.mp4", limits, tmp_path)
    assert ended.code == 0, ended.stderr
    stats = json.loads(ended.stderr.strip().splitlines()[-1])
    assert stats["streams_decoded"] == [1]
    assert stats["limits"] == {"as": 768 << 20, "cpu": 63, "fsize": 0, "nproc": 0}
    assert (tmp_path / "pcm").stat().st_size == stats["samples"] * 2


def test_the_decode_child_answers_a_refusal_on_its_last_line(tmp_path: Path) -> None:
    from loom_extractor import child

    if child.landlock_abi() < 1:
        pytest.skip("this kernel has no Landlock")
    limits = {"mode": "probe", "memory_bytes": 768 << 20, "cpu_s": 30, "private_dir": ""}
    ended = _child_run(MEDIA / "mislabelled.wav", limits, tmp_path)
    assert ended.code == service.child.EXIT_REFUSED
    with pytest.raises(service.Refused) as refused:
        pipeline._decode_answer(ended)
    assert refused.value.code == "format_mismatch"
