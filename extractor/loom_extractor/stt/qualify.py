"""What a transcriber declares: a format, and each of its `speakers` and `word_times`,
only when its profile's qualification record passes the floors that
docs/architecture/document-extraction.md lists under "Transcriber qualification".

`bench/transcriber.py` measures a profile on held-out recordings and writes the
record. The image carries one record per profile in `qualification/`, committed only
from an approved run, and an operator may mount another one instead
(`LOOM_EXTRACTOR_STT_QUALIFICATION_FILE`). A record binds to the build it measured,
by its model pins and parser version. Each row's verdict is recomputed here from the
record's interval against `FLOORS`, and the verdicts the record carries are never
read, so raising a floor voids an old record at once. With no record, a run that
failed on a recording, a record of another build or a real-time factor over
`MAX_RTF`, nothing is declared.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any, Literal, cast

from loom_extractor.stt import models
from loom_extractor.stt.config import SttConfig
from loom_extractor.stt.profiles import MEDIA_FORMATS, Declared, declared_by_profile

Key = tuple[str, str, str]  # (format, slice, metric)
Verdict = Literal["pass", "fail", "unresolved", "withheld"]
VERDICTS: tuple[Verdict, ...] = ("pass", "fail", "unresolved", "withheld")

# Each a share where higher passes; equal to the page's table (tests/unit/test_extraction_gates.py).
FLOORS: dict[Key, float] = {
    ("audio", "clean long-form", "word accuracy"): 0.85,
    ("audio", "with speakers", "speaker accuracy"): 0.75,
    ("audio", "three or more speakers", "speaker-attributed word accuracy"): 0.75,
    ("audio", "over 300 s with word times", "words timed within 0.5 s"): 0.90,
    ("audio", "every slice", "announced loss"): 1.00,
    ("video", "held-out video", "word accuracy"): 0.85,
    ("video", "held-out video", "announced loss"): 1.00,
}
# The one row that carries a matched share.
WORD_TIMES: Key = ("audio", "over 300 s with word times", "words timed within 0.5 s")
# The rows each format and capability is declared on.
REQUIRES: dict[str, tuple[Key, ...]] = {
    "audio": (
        ("audio", "clean long-form", "word accuracy"),
        ("audio", "every slice", "announced loss"),
    ),
    "video": (
        ("video", "held-out video", "word accuracy"),
        ("video", "held-out video", "announced loss"),
    ),
    "speakers": (
        ("audio", "with speakers", "speaker accuracy"),
        ("audio", "three or more speakers", "speaker-attributed word accuracy"),
    ),
    "word_times": (WORD_TIMES,),
}
MAX_RTF = 1.0  # wall seconds per media second, on the threads and machine the record names
MIN_RECORDINGS = 8  # a row measured on fewer is withheld
# A word-time row whose matched words are a smaller share of the reference's is withheld:
# the alignment it was measured on is not reliable.
MIN_MATCHED_SHARE = 0.70
RECORD_VERSION = 1
RECORD_DIR = Path(__file__).resolve().parent / "qualification"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_log = logging.getLogger("loom_extractor.stt")


@dataclass(frozen=True)
class Measure:
    format: str
    slice: str
    metric: str
    value: float  # the share over the slice's recordings
    lb: float  # its 95% interval, recordings resampled
    ub: float
    n: int  # recordings
    clusters: int
    withheld: str  # "", or why the row carries no verdict
    matched_share: float | None  # word-time rows: the reference words matched
    verdict: Verdict  # as the run read it; never read here

    @property
    def key(self) -> Key:
        return (self.format, self.slice, self.metric)


@dataclass(frozen=True)
class HeldOut:
    sha256: str  # of the manifest and each recording's sha256
    file_sha256s: tuple[str, ...]  # sorted
    files: int
    seconds: float  # decoded
    slices: dict[str, int]  # recordings per slice


@dataclass(frozen=True)
class Rtf:
    arch: str
    logical_cores: int
    threads: int
    value: float  # wall seconds per decoded second, over the recordings transcribed


@dataclass(frozen=True)
class Record:
    record_version: int
    profile: str
    backend: str
    model: str
    pins_sha256: str
    parser_version: str
    held_out: HeldOut
    regression_sha256: str  # the committed media fixtures at the run
    measures: tuple[Measure, ...]
    rtf: Rtf
    failed: int  # recordings the run could not transcribe

    @staticmethod
    def of(raw: bytes) -> Record:
        """The record in `raw`, or ValueError naming the first field that is missing,
        extra, of the wrong type or out of its range (`_measure` says what a row holds)."""
        doc = _object(json.loads(raw), Record, "the record")
        if _whole(doc["record_version"], "record_version") != RECORD_VERSION:
            raise ValueError(f"record_version must be {RECORD_VERSION}")
        held = _object(doc["held_out"], HeldOut, "held_out")
        sha256s = held["file_sha256s"]
        if not isinstance(sha256s, list) or not all(_digest(s) for s in sha256s):
            raise ValueError("held_out.file_sha256s must be a list of SHA-256 digests")
        slices = held["slices"]
        if not isinstance(slices, dict) or not all(_count(v) for v in slices.values()):
            raise ValueError("held_out.slices must map each slice to a count")
        rtf = _object(doc["rtf"], Rtf, "rtf")
        if not isinstance(doc["measures"], list):
            raise ValueError("measures must be a list")
        measures = tuple(_measure(m, i) for i, m in enumerate(doc["measures"]))
        if len({m.key for m in measures}) < len(measures):
            raise ValueError("measures holds a row twice")
        return Record(
            record_version=RECORD_VERSION,
            profile=_text(doc["profile"], "profile"),
            backend=_text(doc["backend"], "backend"),
            model=_text(doc["model"], "model"),
            pins_sha256=_sha256(doc["pins_sha256"], "pins_sha256"),
            parser_version=_text(doc["parser_version"], "parser_version"),
            held_out=HeldOut(
                sha256=_sha256(held["sha256"], "held_out.sha256"),
                file_sha256s=tuple(sha256s),
                files=_whole(held["files"], "held_out.files"),
                seconds=_number(held["seconds"], "held_out.seconds"),
                slices=dict(slices),
            ),
            regression_sha256=_sha256(doc["regression_sha256"], "regression_sha256"),
            measures=measures,
            rtf=Rtf(
                arch=_text(rtf["arch"], "rtf.arch"),
                logical_cores=_whole(rtf["logical_cores"], "rtf.logical_cores"),
                threads=_whole(rtf["threads"], "rtf.threads"),
                value=_number(rtf["value"], "rtf.value"),
            ),
            failed=_whole(doc["failed"], "failed"),
        )

    def to_json(self) -> bytes:
        return (json.dumps(asdict(self), indent=2, sort_keys=True) + "\n").encode()

    def measure(self, key: Key) -> Measure | None:
        return next((m for m in self.measures if m.key == key), None)


def _object(doc: Any, cls: type, where: str) -> dict[str, Any]:
    names = {f.name for f in fields(cls)}
    if not isinstance(doc, dict) or set(doc) != names:
        raise ValueError(f"{where} must be an object of exactly: {', '.join(sorted(names))}")
    return doc


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{where} must be a string")
    return value


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _whole(value: Any, where: str) -> int:
    if not _count(value):
        raise ValueError(f"{where} must be a whole number of 0 or more")
    return cast(int, value)


def _number(value: Any, where: str) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool):
        try:
            number = float(value)
        except OverflowError:  # a JSON integer past the largest float
            number = math.inf
        if 0 <= number < math.inf:  # also refuses nan
            return number
    raise ValueError(f"{where} must be a finite number of 0 or more")


def _share(value: Any, where: str) -> float:
    if (share := _number(value, where)) > 1:
        raise ValueError(f"{where} must be a number from 0 to 1")
    return share


def _digest(value: Any) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _sha256(value: Any, where: str) -> str:
    if not _digest(value):
        raise ValueError(f"{where} must be a SHA-256 digest")
    return cast(str, value)


def _measure(doc: Any, i: int) -> Measure:
    """The row in `doc`. `row_verdict` reads its bounds and its share as they are, so
    its interval must hold its value, and the `WORD_TIMES` row alone has a share."""
    where = f"measures[{i}]"
    d = _object(doc, Measure, where)
    if d["verdict"] not in VERDICTS:
        raise ValueError(f"{where}.verdict must be one of {', '.join(VERDICTS)}")
    matched = d["matched_share"]
    m = Measure(
        format=_text(d["format"], f"{where}.format"),
        slice=_text(d["slice"], f"{where}.slice"),
        metric=_text(d["metric"], f"{where}.metric"),
        value=_share(d["value"], f"{where}.value"),
        lb=_share(d["lb"], f"{where}.lb"),
        ub=_share(d["ub"], f"{where}.ub"),
        n=_whole(d["n"], f"{where}.n"),
        clusters=_whole(d["clusters"], f"{where}.clusters"),
        withheld=_text(d["withheld"], f"{where}.withheld"),
        matched_share=None if matched is None else _share(matched, f"{where}.matched_share"),
        verdict=d["verdict"],
    )
    if not m.lb <= m.value <= m.ub:
        raise ValueError(f"{where} must have lb <= value <= ub")
    if (m.matched_share is None) == (m.key == WORD_TIMES):
        raise ValueError(f"{where}.matched_share must be a share on the word-time row, else null")
    return m


def shortfall(n: int, matched_share: float | None) -> str:
    """Why a row measured on `n` recordings, with this matched share, carries no
    verdict; "" when it does."""
    if n < MIN_RECORDINGS:
        return f"{n} recordings, under {MIN_RECORDINGS}"
    if matched_share is not None and matched_share < MIN_MATCHED_SHARE:
        return f"{matched_share:.2f} of the reference words matched, under {MIN_MATCHED_SHARE}"
    return ""


def row_verdict(m: Measure | None, floor: float) -> tuple[Verdict, str]:
    """A row's verdict against `floor`, with the reason. A floor of 1 is an exact
    check, as every loss is announced or it is not; any other passes when the whole
    interval is above it and fails when the whole interval is below it, the rule of
    the benchmarks' paired gates (`bench/_gate.py`, `verdict_for`)."""
    if m is None:
        return "withheld", "no measure"
    if why := m.withheld or shortfall(m.n, m.matched_share):
        return "withheld", why
    if floor == 1.0:
        if m.value == 1.0:
            return "pass", "every one"
        return "fail", f"{m.value:.3f} is under 1.00"
    if m.lb > floor:
        return "pass", f"lower bound {m.lb:.3f} clears {floor:.2f}"
    if m.ub < floor:
        return "fail", f"upper bound {m.ub:.3f} is below {floor:.2f}"
    return "unresolved", f"the interval {m.lb:.3f} to {m.ub:.3f} straddles {floor:.2f}"


def build(stt: SttConfig) -> dict[str, str]:
    """What a record names of the build it qualifies, each of which must equal this
    build's."""
    caps = declared_by_profile(stt).formats["audio"]
    return {
        "profile": caps.profile,
        "backend": caps.backend,
        "model": caps.model,
        "pins_sha256": models.pins_sha256(stt.profile),
        "parser_version": caps.parser_version,
    }


def load(stt: SttConfig) -> Record | None:
    """The operator's record when `LOOM_EXTRACTOR_STT_QUALIFICATION_FILE` is set, else
    the image's for the profile on the local backend, None when the image has none (and
    always on the openai_compatible backend, whose endpoint the image never measured). A
    file that cannot be read or is not a valid record refuses the start (SystemExit
    naming it)."""
    if stt.qualification_file is None and stt.backend != "local":
        return None
    path = stt.qualification_file or RECORD_DIR / f"{stt.profile}.json"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if stt.qualification_file is None:
            return None
        raise SystemExit(f"the qualification record {path} does not exist") from None
    except OSError as e:
        raise SystemExit(f"the qualification record {path} cannot be read: {e.strerror}") from None
    try:
        return Record.of(raw)
    except (ValueError, RecursionError) as e:
        raise SystemExit(f"the qualification record {path} is not valid: {e}") from None


def _void(record: Record | None, stt: SttConfig) -> str:
    """Why `record` qualifies nothing on this build; "" when its rows decide."""
    if record is None:
        on = "" if stt.backend == "local" else f" on the {stt.backend} backend"
        return f"there is no qualification record for the {stt.profile} profile{on}"
    if record.failed:
        return f"its qualification run failed on {record.failed} recordings"
    for name, value in build(stt).items():
        if getattr(record, name) != value:
            return f"its qualification record is of another build: {name} differs"
    if record.rtf.value > MAX_RTF:
        return f"its real-time factor {record.rtf.value:.2f} is over {MAX_RTF}"
    return ""


def declared(record: Record | None, stt: SttConfig) -> Declared:
    """The formats and capabilities `record` qualifies: a format when each of its rows
    passes, and `speakers` and `word_times` when the profile has them and each of their
    rows passes; `word_confidence` is the profile's, which the startup check verifies.
    One log line says what is declared and why the rest is not."""
    if why := _void(record, stt):
        _log.warning("the transcriber declares no format: %s", why)
        return Declared({})
    assert record is not None
    short = {
        key: verdict
        for key, floor in FLOORS.items()
        if (verdict := row_verdict(record.measure(key), floor))[0] != "pass"
    }

    def qualified(name: str) -> bool:
        return not any(key in short for key in REQUIRES[name])

    full = declared_by_profile(stt).formats["audio"]
    caps = replace(
        full,
        speakers=full.speakers and qualified("speakers"),
        word_times=full.word_times and qualified("word_times"),
    )
    formats = {fmt: caps for fmt in MEDIA_FORMATS if qualified(fmt)}
    shown = [name for name in ("speakers", "word_times") if getattr(caps, name)]
    rows = "; ".join(f"{' / '.join(key)}: {v} ({reason})" for key, (v, reason) in short.items())
    _log.info(
        "the transcriber declares %s%s%s",
        ", ".join(formats) or "no format",
        f" with {', '.join(shown)}" if formats and shown else "",
        f"; under the floors: {rows}" if rows else "",
    )
    return Declared(formats)
