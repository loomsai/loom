"""The transcriber's settings, from `LOOM_EXTRACTOR_STT_*`. A value out of its bound
refuses the start with a message that names the variable and the bound."""

from __future__ import annotations

import os
import re
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from loom_extractor.stt.profiles import PROFILES

_MIN_MEDIA_SECONDS = 60
_MAX_BYTES = (1024 * 1024, 16 * 1024**3)
Backend = Literal["local", "openai_compatible"]
BACKENDS: tuple[Backend, ...] = ("local", "openai_compatible")
REMOTE = "LOOM_EXTRACTOR_STT_REMOTE_"  # the openai_compatible backend's variables
# A language tag such as `en` or `pt-BR`, as the server reads one.
LANGUAGE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}")
# The remote model's name, which goes into `parser_version` as the server reads it.
_MODEL = re.compile(r"[A-Za-z0-9._:/+-]{1,80}")
TOKEN_MAX_CHARS = 4_096


@dataclass(frozen=True)
class SttConfig:
    profile: Literal["cpu"] = "cpu"
    backend: Backend = "local"
    models_dir: Path = Path("/models")
    work_dir: Path = Path("/work")
    threads: int = 4  # the recognizer's threads in the model process
    max_media_seconds: int = 7_200
    max_bytes: int = 2 * 1024**3
    model_memory_mb: int = 6_144  # the model process's address space
    # An operator's qualification record, read in place of the image's (`qualify.load`).
    qualification_file: Path | None = None
    # The openai_compatible backend: the endpoint every speech region is posted to
    # (`remote`), the model it names, the bearer token's file (read at each job, so a
    # rotated one applies), a CA bundle that replaces the default roots, and the languages
    # it declares ("*": any language tag).
    remote_url: str = ""
    remote_model: str = ""
    remote_token_file: Path | None = None
    remote_ca_file: Path | None = None
    remote_languages: tuple[str, ...] = ("*",)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> SttConfig | None:
        """The settings, or None when `LOOM_EXTRACTOR_STT` is unset or `off`."""
        from loom_extractor.service import number

        mode = env.get("LOOM_EXTRACTOR_STT", "off")
        if mode not in ("on", "off"):
            raise SystemExit("LOOM_EXTRACTOR_STT must be on or off")
        if mode == "off":
            return None
        d = cls()
        profile = env.get("LOOM_EXTRACTOR_STT_PROFILE", d.profile)
        if profile not in PROFILES:
            raise SystemExit(f"LOOM_EXTRACTOR_STT_PROFILE must be one of: {', '.join(PROFILES)}")
        backend = env.get("LOOM_EXTRACTOR_STT_BACKEND", d.backend)
        if backend not in BACKENDS:
            raise SystemExit(f"LOOM_EXTRACTOR_STT_BACKEND must be {' or '.join(BACKENDS)}")
        models = env.get("LOOM_EXTRACTOR_STT_MODELS_DIR", str(d.models_dir))
        work = env.get("LOOM_EXTRACTOR_STT_WORK_DIR", str(d.work_dir))
        if not (os.path.isabs(models) and os.path.isabs(work)):
            raise SystemExit(
                "LOOM_EXTRACTOR_STT_MODELS_DIR and LOOM_EXTRACTOR_STT_WORK_DIR"
                " must be absolute paths"
            )
        record = env.get("LOOM_EXTRACTOR_STT_QUALIFICATION_FILE", "")
        if record and not os.path.isabs(record):
            raise SystemExit("LOOM_EXTRACTOR_STT_QUALIFICATION_FILE must be an absolute path")
        config = cls(
            profile=cast(Literal["cpu"], profile),
            backend=backend,
            models_dir=Path(models),
            work_dir=Path(work),
            threads=number(env, "LOOM_EXTRACTOR_STT_THREADS", d.threads, int),
            max_media_seconds=number(
                env, "LOOM_EXTRACTOR_STT_MAX_MEDIA_SECONDS", d.max_media_seconds, int
            ),
            max_bytes=number(env, "LOOM_EXTRACTOR_STT_MAX_BYTES", d.max_bytes, int),
            model_memory_mb=number(
                env, "LOOM_EXTRACTOR_STT_MODEL_MEMORY_MB", d.model_memory_mb, int
            ),
            qualification_file=Path(record) if record else None,
            **remote_settings(env, backend),
        )
        config.check()
        return config

    def check(self) -> None:
        """SystemExit naming the first setting out of its bound."""
        p = PROFILES[self.profile]
        if not 1 <= self.threads <= 64:
            raise SystemExit("LOOM_EXTRACTOR_STT_THREADS must be 1 to 64")
        if not _MIN_MEDIA_SECONDS <= self.max_media_seconds <= p.max_media_seconds:
            raise SystemExit(
                f"LOOM_EXTRACTOR_STT_MAX_MEDIA_SECONDS must be {_MIN_MEDIA_SECONDS} to "
                f"{p.max_media_seconds} on the {p.name} profile: speaker clustering memory "
                "grows with the square of the length"
            )
        if not _MAX_BYTES[0] <= self.max_bytes <= _MAX_BYTES[1]:
            raise SystemExit(
                f"LOOM_EXTRACTOR_STT_MAX_BYTES must be {_MAX_BYTES[0]} to {_MAX_BYTES[1]}"
            )
        needed = p.memory_mb_for(self.max_media_seconds)
        if self.model_memory_mb < needed:
            raise SystemExit(
                f"LOOM_EXTRACTOR_STT_MODEL_MEMORY_MB must be at least {needed} for "
                f"LOOM_EXTRACTOR_STT_MAX_MEDIA_SECONDS {self.max_media_seconds}"
            )


def read_token(path: Path) -> str:
    """The bearer token in `path`, its surrounding whitespace dropped; ValueError
    unless it is 1 to TOKEN_MAX_CHARS printable ASCII characters."""
    token = path.read_text(encoding="ascii", errors="replace").strip()
    if not 1 <= len(token) <= TOKEN_MAX_CHARS or not (token.isascii() and token.isprintable()):
        raise ValueError(f"the token must be 1 to {TOKEN_MAX_CHARS} printable characters")
    return token


def _https_url(url: str) -> bool:
    """An https URL with a host, and no user name, query or fragment."""
    try:
        parts = urlsplit(url)
        port = parts.port  # ValueError past 65535
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and port != 0
        and not (parts.query or parts.fragment)
    )


def remote_settings(env: Mapping[str, str], backend: str) -> dict[str, Any]:
    """The openai_compatible backend's settings; SystemExit naming the first that is
    out of its bound, or any set on the local backend, where it would be a mistake."""
    if backend == "local":
        if named := sorted(k for k, v in env.items() if k.startswith(REMOTE) and v):
            raise SystemExit(f"{named[0]} is set but LOOM_EXTRACTOR_STT_BACKEND is local")
        return {}
    url = env.get(f"{REMOTE}URL", "")
    if not _https_url(url):
        raise SystemExit(
            f"{REMOTE}URL must be an https URL with a host and no user name, query or fragment"
        )
    model = env.get(f"{REMOTE}MODEL", "")
    if not model:
        raise SystemExit(f"{REMOTE}MODEL must be set for the openai_compatible backend")
    if not _MODEL.fullmatch(model):
        raise SystemExit(f"{REMOTE}MODEL must be 1 to 80 letters, digits or . _ : / + -")
    token = env.get(f"{REMOTE}TOKEN_FILE", "")
    if token:
        try:
            read_token(Path(token))
        except (OSError, ValueError) as e:
            why = e.strerror if isinstance(e, OSError) else str(e)
            raise SystemExit(f"{REMOTE}TOKEN_FILE must be a readable file: {why}") from None
    ca = env.get(f"{REMOTE}CA_FILE", "")
    if ca:
        try:
            ssl.create_default_context(cafile=ca)
        except (OSError, ssl.SSLError):
            raise SystemExit(
                f"{REMOTE}CA_FILE must be a readable file of PEM certificates"
            ) from None
    raw = env.get(f"{REMOTE}LANGUAGES", "*")
    languages = tuple(dict.fromkeys(tag.strip() for tag in raw.split(",")))
    if languages != ("*",) and not all(LANGUAGE.fullmatch(tag) for tag in languages):
        raise SystemExit(f"{REMOTE}LANGUAGES must be * or BCP-47 tags joined by commas")
    return {
        "remote_url": url.rstrip("/"),
        "remote_model": model,
        "remote_token_file": Path(token) if token else None,
        "remote_ca_file": Path(ca) if ca else None,
        "remote_languages": languages,
    }
