"""The options of one transcription (`/v1/extract` query fields), checked against
the format's declared capabilities. A refusal is `invalid_option` and names the
option first."""

from __future__ import annotations

import contextlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass

from loom_extractor.service import Refused
from loom_extractor.stt.config import LANGUAGE, SttConfig
from loom_extractor.stt.profiles import FormatCaps

DEADLINE_FACTORS = (0.1, 4.0)
MAX_VOCABULARY = 100  # terms, each of 1 to MAX_TERM_CHARS: the server's bounds
MAX_TERM_CHARS = 64
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


@dataclass(frozen=True)
class JobOptions:
    # "auto" or a declared language ("*" declares any tag). The cpu profile recognizes
    # its languages without a hint, so a language is accepted and changes nothing there;
    # a remote endpoint is sent it.
    language: str
    diarize: bool
    max_media_seconds: int  # the caller's bound, at most the transcriber's
    deadline_factor: float  # the job's deadline: media seconds x this, plus slack
    vocabulary: tuple[str, ...] = ()  # terms a remote endpoint is prompted with


def _refused(option: str, message: str) -> Refused:
    return Refused("invalid_option", f"{option}: {message}")


def _boolean(name: str, value: str) -> bool:
    if value not in ("true", "false"):
        raise _refused(name, "true or false")
    return value == "true"


def _whole(name: str, value: str, low: int, high: int) -> int:
    whole = low - 1  # refused unless it reads as a number
    # ASCII digits only: `isdigit` also takes "²", which `int` refuses, as it refuses a
    # string past its digit limit.
    if value.isascii() and value.isdigit():
        with contextlib.suppress(ValueError):
            whole = int(value)
    if not low <= whole <= high:
        raise _refused(name, f"a whole number of {low} to {high}")
    return whole


def _factor(name: str, value: str) -> float:
    low, high = DEADLINE_FACTORS
    try:
        factor = float(value)
    except ValueError:
        factor = math.nan
    if not low <= factor <= high:  # also refuses nan
        raise _refused(name, f"a number of {low} to {high}")
    return factor


def _vocabulary(value: str) -> tuple[str, ...]:
    """A JSON list of terms, as the server sends one."""
    try:
        terms = json.loads(value)
    except ValueError:
        terms = None
    if (
        not isinstance(terms, list)
        or len(terms) > MAX_VOCABULARY
        or not all(isinstance(t, str) and 1 <= len(t) <= MAX_TERM_CHARS for t in terms)
        or any(_CONTROL.search(t) for t in terms)
    ):
        raise _refused(
            "vocabulary",
            f"a JSON list of at most {MAX_VOCABULARY} terms of 1 to {MAX_TERM_CHARS} characters",
        )
    return tuple(terms)


def parse_options(params: Mapping[str, str], caps: FormatCaps, stt: SttConfig) -> JobOptions:
    """The job's options from `params` (the query fields less `format` and `name`)."""
    for name in sorted(params):
        if name not in caps.options:
            raise _refused(name, "this route takes no such option")
    language = params.get("language", "auto")
    if "*" in caps.languages:
        if language != "auto" and not LANGUAGE.fullmatch(language):
            raise _refused("language", "auto or a language tag such as en or pt-BR")
    elif language != "auto" and language not in caps.languages:
        raise _refused("language", f"auto or one of {', '.join(caps.languages)}")
    diarize = _boolean("diarize", params["diarize"]) if "diarize" in params else caps.speakers
    if diarize and not caps.speakers:
        raise _refused("diarize", "this route has no speakers capability")
    seconds = stt.max_media_seconds
    if "max_media_seconds" in params:
        seconds = _whole("max_media_seconds", params["max_media_seconds"], 1, seconds)
    factor = 1.0
    if "deadline_factor" in params:
        factor = _factor("deadline_factor", params["deadline_factor"])
    vocabulary = _vocabulary(params["vocabulary"]) if "vocabulary" in params else ()
    return JobOptions(language, diarize, seconds, factor, vocabulary)
