"""Qualify a transcriber profile on held-out recordings: the record that decides what the
transcriber declares (`extractor/loom_extractor/stt/qualify.py`).

    PYTHONPATH=$PWD .venv/bin/python bench/transcriber.py --held-out <dir> --profile cpu \\
      [--backend local|openai_compatible] [--models /models] [--threads 2] \\
      [--regression tests/fixtures/media] \\
      [--out extractor/loom_extractor/stt/qualification/cpu.json]

`<dir>/manifest.jsonl` holds one line per recording, `{"file", "format": "audio" |
"video", "slices": [...], "reference"}`, with `file` relative to `<dir>` and the
reference in Loom's transcript upload form (docs/guides/transcript-uploads.md): each
turn's speaker and, where the corpus has them, each word's start. `slices` names the
audio rows a recording is scored in (`clean long-form`, `with speakers`, `three or more
speakers`, `over 300 s with word times`); every audio recording is also in `every
slice`, and every video in `held-out video`.

The set is held out: never committed, never used to tune a model or set a floor, and
never changed after a result is seen. A recording equal to a committed media fixture is
refused. Each recording runs through the transcriber's own job (`pipeline.run_job`: the
decode child and the model process under their limits) with every capability of the
profile and no declaration gate, one at a time, timed for the real-time factor. Each
row's value is a ratio of sums over its recordings, with a 95% interval from 10,000
resamples of the recordings (`bench.bootstrap.paired_ratio_bootstrap`); a row on fewer
than `qualify.MIN_RECORDINGS` recordings, or a word-time row whose matched words are
under `qualify.MIN_MATCHED_SHARE` of the reference's, is withheld. The record holds
digests, counts and measures: no date, host, path or name from the set.

With `--backend openai_compatible` each recording's speech goes to the endpoint the
`LOOM_EXTRACTOR_STT_REMOTE_*` variables name, as the transcriber sends it, and the record
qualifies that endpoint's model for an operator to mount; the image carries none.

It runs on Linux with Landlock and the profile's pinned model files, and takes hours of
CPU on a reference node, or an endpoint's spend: run it on request. The record is
committed only from an approved run, never edited by hand, and the run's values go to
docs/benchmarks/results.md.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import shutil
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

ROOT = Path(__file__).resolve().parents[1]
for _path in (str(ROOT / "extractor"), str(ROOT)):  # `python bench/transcriber.py`
    if _path not in sys.path:
        sys.path.insert(0, _path)

from bench.bootstrap import paired_ratio_bootstrap  # noqa: E402
from loom_extractor import __main__ as entry  # noqa: E402
from loom_extractor.service import Config  # noqa: E402
from loom_extractor.stt import models, pipeline, qualify, scoring  # noqa: E402
from loom_extractor.stt.config import BACKENDS, Backend, SttConfig, remote_settings  # noqa: E402
from loom_extractor.stt.options import DEADLINE_FACTORS, JobOptions  # noqa: E402
from loom_extractor.stt.profiles import MEDIA_FORMATS, PROFILES, declared_by_profile  # noqa: E402
from server.knowledge.domain.transcript_upload import (  # noqa: E402
    TranscriptInvalid,
    TranscriptUpload,
    parse_transcript_json,
)

FIXTURES = (ROOT / "tests" / "fixtures" / "media", ROOT / "extractor/loom_extractor/stt/fixtures")
REGRESSION = FIXTURES[0]
RESAMPLES = 10_000
SEED = 7
TIMED_WITHIN_S = 0.5
# The longest deadline a caller may ask: the run times each job and never cuts one short.
_, DEADLINE_FACTOR = DEADLINE_FACTORS
# The row every recording of a format is in; the manifest names the others.
EVERY = {"audio": "every slice", "video": "held-out video"}
NAMED = {fmt: {s for f, s, _ in qualify.FLOORS if f == fmt} - {EVERY[fmt]} for fmt in MEDIA_FORMATS}


@dataclass(frozen=True)
class Recording:
    line: int  # its manifest line: the one name a message gives it
    path: Path
    format: str
    slices: frozenset[str]  # with its format's EVERY
    reference: TranscriptUpload
    sha256: str


@dataclass(frozen=True)
class Done:
    """One recording's transcript, as the transcriber answered it."""

    seconds: float  # decoded
    wall_s: float
    transcript: TranscriptUpload
    lost: frozenset[str]


@dataclass(frozen=True)
class Tally:
    """One recording's part of a row, whose value is the sum of `good` over the sum of
    `total`."""

    good: float
    total: float
    timed: int = 0  # the word-time row: the reference's timed words, `total` of them matched


def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*") if p.is_file())


def fixture_sha256s() -> set[str]:
    """The SHA-256 of every committed media fixture, which no held-out recording may be."""
    return {sha256_file(p) for d in FIXTURES for p in _files(d)}


def regression_sha256(directory: Path) -> str:
    """One digest of the media fixtures at the run: each file's relative path and SHA-256."""
    lines = (f"{p.relative_to(directory).as_posix()} {sha256_file(p)}\n" for p in _files(directory))
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def _speakers(t: TranscriptUpload) -> int:
    return len({turn.speaker for turn in t.turns if turn.speaker})


def _word_times(t: TranscriptUpload) -> bool:
    return all(turn.words and all(w.start is not None for w in turn.words) for turn in t.turns)


# What a reference needs to be scored in a slice, and the words a refusal says it with.
NEEDS: dict[str, tuple[Callable[[TranscriptUpload], bool], str]] = {
    "with speakers": (lambda t: _speakers(t) >= 2, "two or more speakers"),
    "three or more speakers": (lambda t: _speakers(t) >= 3, "three or more speakers"),
    "over 300 s with word times": (
        lambda t: _word_times(t) and max(turn.end for turn in t.turns) > 300,
        "a start on every word and speech past 300 s",
    ),
}


def _recording(directory: Path, line: int, doc: Any) -> Recording:
    def refused(what: str) -> SystemExit:
        return SystemExit(f"manifest line {line}: {what}")

    if not isinstance(doc, dict) or {"file", "format", "slices", "reference"} - set(doc):
        raise refused("an object with file, format, slices and reference is required")
    fmt, slices = doc["format"], doc["slices"]
    if fmt not in MEDIA_FORMATS:
        raise refused(f"format must be one of {', '.join(MEDIA_FORMATS)}")
    if not isinstance(slices, list) or not {str(s) for s in slices} <= NAMED[fmt]:
        raise refused(f"slices must be a list of: {', '.join(sorted(NAMED[fmt])) or 'none'}")
    path = (directory / str(doc["file"])).resolve()
    if not path.is_relative_to(directory.resolve()) or not path.is_file():
        raise refused("file must name a file inside the held-out directory")
    try:
        reference = parse_transcript_json(json.dumps(doc["reference"]).encode())
    except TranscriptInvalid as e:
        raise refused(f"reference: {e}") from None
    if not reference.turns:
        raise refused("reference: no turn has text")
    for name in slices:
        if name in NEEDS and not NEEDS[name][0](reference):
            raise refused(f"a reference in {name!r} needs {NEEDS[name][1]}")
    return Recording(
        line, path, fmt, frozenset({*slices, EVERY[fmt]}), reference, sha256_file(path)
    )


def read_held_out(directory: Path) -> tuple[bytes, list[Recording]]:
    """The manifest's bytes and its recordings, each checked; SystemExit naming the
    first line that is not a recording this harness can score, or that is a committed
    fixture."""
    manifest = (directory / "manifest.jsonl").read_bytes()
    recordings = []
    for line, text in enumerate(manifest.decode().splitlines(), 1):
        if text.strip():
            try:
                doc = json.loads(text)
            except ValueError as e:
                raise SystemExit(f"manifest line {line}: not JSON ({e})") from None
            recordings.append(_recording(directory, line, doc))
    if not recordings:
        raise SystemExit("the manifest lists no recording")
    fixtures = fixture_sha256s()
    for r in recordings:
        if r.sha256 in fixtures:
            raise SystemExit(f"manifest line {r.line}: the file is a committed media fixture")
    return manifest, recordings


async def _transcribe(config: Config, rec: Recording) -> Done:
    assert config.stt is not None
    caps = declared_by_profile(config.stt).formats[rec.format]
    opts = JobOptions("auto", caps.speakers, config.stt.max_media_seconds, DEADLINE_FACTOR)
    job = pipeline.Job.create(config.stt.work_dir)
    try:
        shutil.copyfile(rec.path, job.media)
        started = time.monotonic()
        done = await pipeline.run_job(config, job, rec.format, opts, caps)
        wall_s = time.monotonic() - started
    finally:
        job.remove()
    artifact = json.loads(done.artifact)
    transcript = parse_transcript_json(json.dumps(artifact["transcript"]).encode())
    return Done(done.seconds, wall_s, transcript, frozenset(artifact["coverage"]["lost"]))


async def transcribe_all(config: Config, recordings: Sequence[Recording]) -> list[Done | None]:
    """Each recording's transcript, one at a time; None for one the run failed on."""
    out: list[Done | None] = []
    for rec in recordings:
        try:
            done = await _transcribe(config, rec)
        except Exception as e:  # noqa: BLE001 — a failed recording is counted in the record, and the run goes on
            print(f"manifest line {rec.line}: failed, {getattr(e, 'code', type(e).__name__)}: {e}")
            out.append(None)
            continue
        print(f"manifest line {rec.line}: {done.seconds:.0f} s in {done.wall_s:.0f} s")
        out.append(done)
    return out


def _words(t: TranscriptUpload) -> list[str]:
    return scoring.words(" ".join(turn.text for turn in t.turns))


def _streams(t: TranscriptUpload) -> dict[str, list[str]]:
    streams: dict[str, list[str]] = {}
    for turn in t.turns:
        streams.setdefault(turn.speaker, []).extend(scoring.words(turn.text))
    return streams


def _segments(t: TranscriptUpload) -> list[scoring.Segment]:
    return [scoring.Segment(turn.speaker, turn.start, turn.end) for turn in t.turns]


def _timed(t: TranscriptUpload) -> list[scoring.Word]:
    return [scoring.Word(w.text, w.start) for turn in t.turns for w in turn.words]


def word_accuracy(rec: Recording, done: Done) -> Tally:
    r = _words(rec.reference)
    return Tally(len(r) - scoring.edits(r, _words(done.transcript)), len(r))


def speaker_accuracy(rec: Recording, done: Done) -> Tally:
    ref, hyp = _segments(rec.reference), _segments(done.transcript)
    error, scored = scoring.speaker_error(ref, hyp, done.seconds)
    return Tally(scored - error, scored)


def attributed_accuracy(rec: Recording, done: Done) -> Tally:
    streams = _streams(rec.reference)
    words = sum(map(len, streams.values()))
    return Tally(words - scoring.cp_word_errors(streams, _streams(done.transcript)), words)


def timed_within(rec: Recording, done: Done) -> Tally:
    errors, timed = scoring.word_time_errors(_timed(rec.reference), _timed(done.transcript))
    return Tally(sum(e <= TIMED_WITHIN_S for e in errors), len(errors), timed)


def announced_loss(rec: Recording, done: Done) -> Tally:
    """Of the capabilities the transcript lacks, those its artifact names as lost."""
    hyp = done.transcript
    lacks = {
        "speakers": _speakers(hyp) < 2 <= _speakers(rec.reference),
        "word_times": any(w.start is None for turn in hyp.turns for w in turn.words),
        "visual": rec.format == "video",
    }
    lacking = {name for name, lacked in lacks.items() if lacked}
    return Tally(len(lacking & done.lost), len(lacking))


METRICS: dict[str, Callable[[Recording, Done], Tally]] = {
    "word accuracy": word_accuracy,
    "speaker accuracy": speaker_accuracy,
    "speaker-attributed word accuracy": attributed_accuracy,
    "words timed within 0.5 s": timed_within,
    "announced loss": announced_loss,
}


def _share(x: float) -> float:
    return min(1.0, max(0.0, x))


def measure(key: qualify.Key, tallies: Sequence[Tally]) -> qualify.Measure:
    """The row of `key` over its recordings' tallies. A floor of 1 is an exact check:
    its value is the share itself, 1 when nothing was lacking, and its interval that
    value. Any other row is a ratio of sums with its bootstrap interval, widened to hold
    the value where a percentile misses it by a rounding step, as a record's must."""
    fmt, slice_, metric = key
    floor = qualify.FLOORS[key]
    matched = None
    if key == qualify.WORD_TIMES:
        timed = sum(t.timed for t in tallies)
        matched = sum(t.total for t in tallies) / timed if timed else 0.0
    if floor == 1.0:
        good, total = sum(t.good for t in tallies), sum(t.total for t in tallies)
        value = lb = ub = good / total if total else 1.0
        clusters = len(tallies)
    else:
        boot = paired_ratio_bootstrap(
            [(t.good, t.total) for t in tallies], resamples=RESAMPLES, seed=SEED
        )
        value, clusters = boot.mean, boot.clusters
        lb, ub = min(boot.lb, value), max(boot.ub, value)
    m = qualify.Measure(
        format=fmt,
        slice=slice_,
        metric=metric,
        value=_share(value),
        lb=_share(lb),
        ub=_share(ub),
        n=len(tallies),
        clusters=clusters,
        withheld=qualify.shortfall(len(tallies), matched),
        matched_share=matched,
        verdict="withheld",
    )
    return replace(m, verdict=qualify.row_verdict(m, floor)[0])


def measures(
    recordings: Sequence[Recording], outcomes: Sequence[Done | None]
) -> tuple[qualify.Measure, ...]:
    """Every row of `qualify.FLOORS` over the recordings the run transcribed."""
    rows = []
    for key in qualify.FLOORS:
        fmt, slice_, metric = key
        tallies = [
            METRICS[metric](rec, done)
            for rec, done in zip(recordings, outcomes, strict=True)
            if done is not None and rec.format == fmt and slice_ in rec.slices
        ]
        rows.append(measure(key, tallies))
    return tuple(rows)


def make_record(
    stt: SttConfig,
    manifest: bytes,
    recordings: Sequence[Recording],
    outcomes: Sequence[Done | None],
    *,
    regression: Path = REGRESSION,
) -> qualify.Record:
    done = [d for d in outcomes if d is not None]
    if not done:
        raise SystemExit("the run transcribed no recording")
    seconds = sum(d.seconds for d in done)
    sha256s = "".join(f"{r.sha256}\n" for r in recordings).encode()
    return qualify.Record(
        record_version=qualify.RECORD_VERSION,
        **qualify.build(stt),
        held_out=qualify.HeldOut(
            sha256=hashlib.sha256(manifest + sha256s).hexdigest(),
            file_sha256s=tuple(sorted(r.sha256 for r in recordings)),
            files=len(recordings),
            seconds=round(seconds, 1),
            slices=dict(sorted(Counter(s for r in recordings for s in r.slices).items())),
        ),
        regression_sha256=regression_sha256(regression),
        measures=measures(recordings, outcomes),
        rtf=qualify.Rtf(
            arch=platform.machine(),
            logical_cores=os.cpu_count() or 0,
            threads=stt.threads,
            value=round(sum(d.wall_s for d in done) / seconds, 3),
        ),
        failed=len(outcomes) - len(done),
    )


def _lines(record: qualify.Record, stt: SttConfig) -> Iterable[str]:
    for key, floor in qualify.FLOORS.items():
        m = record.measure(key)
        verdict, why = qualify.row_verdict(m, floor)
        shown = f"{m.value:.3f} [{m.lb:.3f}, {m.ub:.3f}] n={m.n}" if m else "no measure"
        yield f"{' / '.join(key)}: {shown}, floor {floor:.2f}: {verdict} ({why})"
    rtf = record.rtf
    yield (
        f"real-time factor {rtf.value:.3f} on {rtf.threads} threads, {rtf.arch} with "
        f"{rtf.logical_cores} logical cores (at most {qualify.MAX_RTF}); failed {record.failed}"
    )
    declared = qualify.declared(record, stt)
    caps = next(iter(declared.formats.values()), None)
    held = [n for n in ("speakers", "word_times") if caps and getattr(caps, n)]
    yield f"declares: {', '.join(declared.formats) or 'no format'}" + (
        f" with {', '.join(held)}" if held else ""
    )


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--held-out", type=Path, required=True)
    parser.add_argument("--profile", choices=sorted(PROFILES), default="cpu")
    parser.add_argument(
        "--backend",
        choices=BACKENDS,
        default="local",
        help="openai_compatible: the endpoint the LOOM_EXTRACTOR_STT_REMOTE_* variables name",
    )
    parser.add_argument("--models", type=Path, default=Path("/models"))
    parser.add_argument("--threads", type=int, default=2, help="the chart's threads per job")
    parser.add_argument("--regression", type=Path, default=REGRESSION)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.backend != "local" and args.out is None:
        parser.error(f"--backend {args.backend} needs --out: the image holds no endpoint's record")
    remote = remote_settings(os.environ, args.backend)
    manifest, recordings = read_held_out(args.held_out)
    profile = PROFILES[args.profile]
    with tempfile.TemporaryDirectory(prefix="loom-qualify-") as work:
        stt = SttConfig(
            profile=cast(Literal["cpu"], args.profile),
            backend=cast(Backend, args.backend),
            models_dir=args.models.resolve(),
            work_dir=Path(work),
            threads=args.threads,
            max_media_seconds=profile.max_media_seconds,
            model_memory_mb=profile.memory_mb_for(profile.max_media_seconds),
            **remote,
        )
        stt.check()
        config = Config(token="-" * 16, stt=stt)  # no call reaches it: the token is not read
        entry.refuse_unconfinable_stt(config)
        models.verify(stt.models_dir, stt.profile)
        outcomes = asyncio.run(transcribe_all(config, recordings))
    record = make_record(stt, manifest, recordings, outcomes, regression=args.regression)
    out = args.out or qualify.RECORD_DIR / f"{args.profile}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(record.to_json())
    for line in _lines(record, stt):
        print(line)
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
