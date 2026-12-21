"""The decode child of one transcription: `python -P -m loom_extractor.stt.decode
<limits JSON>`, with a read-only descriptor of the job's media inherited at
`limits["fd"]`, its one way to the body: Landlock leaves it no path under the work
directory. Mode `probe` reads the container's streams and duration; mode `decode`
writes the first audio stream to stdout as mono 16 kHz s16le PCM. Either writes its
result (`Probe`, `DecodeStats`) or a refusal (`{"error": {"code", "message"}}`, exit
3) as the last line of stderr.

It dies with the service (`child.die_with_parent`) and confines itself as a document
child does (no socket, no new privilege, Landlock reads, no process and no thread, its
memory, CPU and file limits) before it imports the decoder. The container is opened
with a named demuxer, so the decoder never guesses one (a playlist or a list that
names other files), through Python's file object, never a URL. Every stream's decoder
is held to the audio decoders (`AUDIO_DECODERS`), so no video decoder opens, not even
while the streams are probed.
"""

from __future__ import annotations

import json
import os
import resource
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, BinaryIO, Final

from loom_extractor import child

if TYPE_CHECKING:
    import av.container

EXIT_REFUSED = child.EXIT_REFUSED
EXIT_RESOURCE_LIMIT = child.EXIT_RESOURCE_LIMIT
SAMPLE_RATE: Final = 16_000  # the PCM this child writes: mono s16le at this rate
# A sniffed signature -> the demuxer that reads it.
CONTAINERS = {
    "mp3": "mp3",
    "aac": "aac",
    "wav": "wav",
    "flac": "flac",
    "ogg": "ogg",
    "matroska": "matroska",
    "mp4": "mov",
}
AUDIO_DECODERS = (
    "mp3float", "mp3", "aac", "opus", "vorbis", "flac", "alac", "pcm_s16le", "pcm_s24le",
    "pcm_s32le", "pcm_f32le", "pcm_u8", "pcm_mulaw", "pcm_alaw",
)  # fmt: skip
OPEN_OPTIONS = {
    "codec_whitelist": ",".join(AUDIO_DECODERS),
    "format_whitelist": ",".join(sorted(set(CONTAINERS.values()))),
    "probesize": "5000000",
    "analyzeduration": "10000000",
}
_HEAD = 64


class Refused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def sniff(head: bytes) -> str | None:
    """The container a file's first bytes name, or None for no media signature."""
    if head.startswith(b"ID3"):
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF:
        if head[1] & 0xF6 == 0xF0:  # 12-bit sync, layer 0: ADTS
            return "aac"
        if head[1] & 0xE0 == 0xE0 and head[1] & 0x06:  # 11-bit sync, a layer: MPEG audio
            return "mp3"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    signatures = {b"fLaC": "flac", b"OggS": "ogg", b"\x1a\x45\xdf\xa3": "matroska"}
    if head[:4] in signatures:
        return signatures[head[:4]]
    if head[4:8] == b"ftyp":
        return "mp4"
    return None


@dataclass(frozen=True)
class Probe:
    container: str
    duration_s: float | None  # None when the container gives none
    audio_index: int
    audio_decoder: str
    video_streams: int  # streams of pictures, attached cover pictures left out

    @staticmethod
    def of(doc: Mapping[str, Any]) -> Probe:
        """A probe child's answer, each field checked (ValueError)."""
        duration = doc.get("duration_s")
        fields = (
            isinstance(doc.get("container"), str)
            and (duration is None or isinstance(duration, int | float) and 0 <= duration)
            and type(doc.get("audio_index")) is int
            and isinstance(doc.get("audio_decoder"), str)
            and type(doc.get("video_streams")) is int
        )
        if not fields:
            raise ValueError("the probe's answer is not a probe")
        return Probe(
            doc["container"],
            None if duration is None else float(duration),
            doc["audio_index"],
            doc["audio_decoder"],
            doc["video_streams"],
        )


@dataclass(frozen=True)
class DecodeStats:
    streams_decoded: tuple[int, ...]  # the streams whose packets were decoded
    samples: int
    vm_peak_kb: int
    limits: Mapping[str, int]  # RLIMIT_AS, CPU, FSIZE and NPROC as set


def open_container(fd: int) -> tuple[av.container.InputContainer, str]:
    """The media at `fd` opened with the demuxer its signature names, every stream's
    decoder held to AUDIO_DECODERS; Refused when it is no media or does not open."""
    import av

    kind = sniff(os.pread(fd, _HEAD, 0))
    if kind is None:
        raise Refused("format_mismatch", "the body is not audio or video this transcriber reads")
    try:
        container = av.open(
            os.fdopen(fd, "rb", closefd=False), "r", format=CONTAINERS[kind], options=OPEN_OPTIONS
        )
    except (av.FFmpegError, ValueError, OSError) as e:
        raise Refused("corrupt", f"the {kind} container does not open: {type(e).__name__}") from e
    for stream in container.streams:
        if stream.codec_context is not None:  # a data or attachment stream has no decoder
            stream.codec_context.options = {"codec_whitelist": OPEN_OPTIONS["codec_whitelist"]}
    return container, kind


def probe(fd: int) -> Probe:
    from av.stream import Disposition

    container, kind = open_container(fd)
    with container:
        audio = [s for s in container.streams if s.type == "audio"]
        if not audio:
            raise Refused("no_speech", "the media holds no audio stream")
        first = audio[0]
        decoder = first.codec_context.name if first.codec_context is not None else ""
        if decoder not in AUDIO_DECODERS:
            raise Refused(
                "unsupported_format", "the audio is in a codec this transcriber does not read"
            )
        pictures = sum(
            1
            for s in container.streams
            if s.type == "video" and not s.disposition & Disposition.attached_pic
        )
        duration = None if container.duration is None else container.duration / 1_000_000
        return Probe(kind, duration, first.index, decoder, pictures)


def _vm_peak_kb() -> int:
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmPeak:"):
                return int(line.split()[1])
    return 0


def _limits() -> dict[str, int]:
    names = {"as": resource.RLIMIT_AS, "cpu": resource.RLIMIT_CPU}
    names |= {"fsize": resource.RLIMIT_FSIZE, "nproc": resource.RLIMIT_NPROC}
    return {name: resource.getrlimit(limit)[0] for name, limit in names.items()}


def decode(fd: int, out: BinaryIO, *, max_samples: int) -> DecodeStats:
    """The first audio stream to `out` as mono 16 kHz s16le, one decoder thread;
    Refused `too_long` past `max_samples`, `corrupt` when the stream cannot be read."""
    import av

    container, _ = open_container(fd)
    written = 0
    decoded: set[int] = set()

    def write(frames: list[av.AudioFrame]) -> None:
        nonlocal written
        for pcm in frames:
            written += pcm.samples
            if written > max_samples:
                raise Refused("too_long", "the audio is longer than its bound")
            out.write(memoryview(pcm.planes[0])[: pcm.samples * 2])

    with container:
        stream = container.streams.audio[0]
        ctx = stream.codec_context
        # No thread may start here (RLIMIT_NPROC 0): a decoder left at its default fails.
        ctx.thread_count = 1
        ctx.thread_type = "NONE"
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        try:
            for packet in container.demux(stream):
                if packet.size:  # the last packet, empty, only flushes the decoder
                    decoded.add(packet.stream_index)
                for frame in packet.decode():
                    write(resampler.resample(frame))
            write(resampler.resample(None))
        except (av.FFmpegError, ValueError) as e:
            raise Refused("corrupt", f"the audio does not decode: {type(e).__name__}") from e
    out.flush()
    return DecodeStats(tuple(sorted(decoded)), written, _vm_peak_kb(), _limits())


def _result(doc: Mapping[str, Any]) -> None:
    sys.stderr.write("\n" + json.dumps(doc) + "\n")
    sys.stderr.flush()


def main(argv: list[str]) -> int:
    limits = json.loads(argv[1])
    child.die_with_parent(limits["parent"])
    child.confine(limits["private_dir"], landlock=True)
    child.limit(limits["memory_bytes"], limits["cpu_s"])
    import av.logging

    av.logging.set_level(None)  # the decoder's own messages would name what it read
    try:
        if limits["mode"] == "probe":
            _result(asdict(probe(limits["fd"])))
        else:
            _result(
                asdict(decode(limits["fd"], sys.stdout.buffer, max_samples=limits["max_samples"]))
            )
    except Refused as e:
        _result({"error": {"code": e.code, "message": str(e)}})
        return EXIT_REFUSED
    except MemoryError:
        return EXIT_RESOURCE_LIMIT
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except MemoryError:
        sys.exit(EXIT_RESOURCE_LIMIT)
