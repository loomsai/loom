"""Transcriber profiles: the model a profile runs, what it delivers and how much
memory its model process needs, and the per-format capabilities a transcriber
declares in `/v1/capabilities`. Pure."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from loom_extractor.stt.config import SttConfig

MEDIA_FORMATS = ("audio", "video")
# The options a local route takes on /v1/extract (`options.parse_options`).
OPTIONS = ("language", "diarize", "max_media_seconds", "deadline_factor")
# A remote route also takes a vocabulary, which the endpoint reads as its prompt.
REMOTE_OPTIONS = ("language", "diarize", "vocabulary", "max_media_seconds", "deadline_factor")
LANGUAGES_CPU = (
    "bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr", "hr", "hu", "it",
    "lt", "lv", "mt", "nl", "pl", "pt", "ro", "ru", "sk", "sl", "sv", "uk",
)  # fmt: skip


@dataclass(frozen=True)
class Profile:
    name: str
    model: str  # in the artifact's parser_version and the capabilities' `model`
    languages: tuple[str, ...]  # recognized without a hint
    speakers: bool
    word_times: bool
    word_confidence: bool
    # The longest media a job takes: speaker clustering's memory grows with the square
    # of the length, and the whole file is clustered in one pass.
    max_media_seconds: int
    memory_mb: tuple[tuple[int, int], ...]  # (up to seconds, model process MiB), ascending
    # The diarizer's runtime spins its threads, so more cost CPU and gain nothing.
    diarizer_threads: int

    def memory_mb_for(self, seconds: int) -> int:
        """The model process memory a job of up to `seconds` needs."""
        return next((mb for upto, mb in self.memory_mb if seconds <= upto), self.memory_mb[-1][1])


PROFILES = {
    "cpu": Profile(
        name="cpu",
        model="transducer-0.6b-int8",
        languages=LANGUAGES_CPU,
        speakers=True,
        word_times=True,
        word_confidence=True,
        max_media_seconds=10_800,
        memory_mb=((7_200, 6_144), (10_800, 8_192)),
        diarizer_threads=2,
    )
}


@dataclass(frozen=True)
class FormatCaps:
    """One format's entry in `/v1/capabilities`: `options` beside the `media` block."""

    options: tuple[str, ...]
    speakers: bool
    word_times: bool
    word_confidence: bool
    languages: tuple[str, ...]
    max_media_seconds: int
    backend: str
    model: str
    profile: str

    @property
    def parser_version(self) -> str:
        """The artifact's `parser_version`, which a qualification record binds to."""
        return f"1+{self.profile}+{self.backend}+{self.model}"

    def to_json(self) -> dict[str, Any]:
        return {k: list(v) if isinstance(v, tuple) else v for k, v in asdict(self).items()}


@dataclass(frozen=True)
class Declared:
    formats: Mapping[str, FormatCaps]  # "audio" and/or "video"; empty: nothing declared


def declared_by_profile(config: SttConfig) -> Declared:
    """Both media formats, each with every capability of the configured profile: what
    `qualify.declared` narrows to what the profile's qualification record passes. On the
    openai_compatible backend speakers stay the profile's, as clustering runs here; the
    endpoint's words carry no confidence, its languages and model are the settings', and
    its word times are declared until the startup check finds an answer without them."""
    p = PROFILES[config.profile]
    caps = FormatCaps(
        options=OPTIONS,
        speakers=p.speakers,
        word_times=p.word_times,
        word_confidence=p.word_confidence,
        languages=p.languages,
        max_media_seconds=config.max_media_seconds,
        backend=config.backend,
        model=p.model,
        profile=p.name,
    )
    if config.backend == "openai_compatible":
        caps = replace(
            caps,
            options=REMOTE_OPTIONS,
            word_times=True,
            word_confidence=False,
            languages=config.remote_languages,
            model=config.remote_model,
        )
    return Declared({fmt: caps for fmt in MEDIA_FORMATS})
