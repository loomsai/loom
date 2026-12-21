"""A judge's configuration and its fingerprint.

A judged score is a measurement, and the judge is part of the instrument: its models in
tier order, its prompt and rubric text, its request budgets and the code that reads its
reply. `fingerprint` names one configuration in a short string that a run, a label or
a gate records, so that scores judged by two configurations never pool unnoticed.

Pure: no settings, and no I/O but `file_digest`'s read. The bench and the server both
import it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from server.core.hashing import sha256_value

_SHA = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class JudgeConfig:
    """Every input of one judge. `models` holds the first tier, then the models a
    cascade falls back to, in order."""

    models: tuple[str, ...]
    prompt_sha256: str
    rubric_sha256: str
    budgets: tuple[tuple[str, int], ...]
    scoring_sha256: str
    verifier_toolset_sha256: str = ""
    grounding_checker: str = ""


def file_digest(path: Path) -> str:
    """The SHA-256 of the file's bytes, hex: what a model reads verbatim."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def text_digest(*parts: str) -> str:
    """The SHA-256, hex, over each part's UTF-8 length (8 bytes, big-endian) then its
    bytes. The length keeps ("ab", "c") apart from ("a", "bc")."""
    h = hashlib.sha256()
    for part in parts:
        data = part.encode()
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)
    return h.hexdigest()


def json_digest(value: Any) -> str:
    """The SHA-256, hex, of the value's canonical JSON (`sha256_value`), so a formatter
    that rewrites a JSON file's layout never changes it."""
    return sha256_value(value)


def fingerprint(config: JudgeConfig) -> str:
    """'jf1:' and the first 32 hex characters of the SHA-256 of the configuration's
    canonical JSON: the models in tier order, the budgets sorted by name, every digest.
    It holds no float, so it is the same on every Python version and platform.

    Raises ValueError on a digest that is not 64 lower-case hex characters (the
    verifier toolset's may be ''), an empty or repeated budget name, a budget that is
    not an int (a bool included), or an empty model name."""
    digests = {
        "prompt": config.prompt_sha256,
        "rubric": config.rubric_sha256,
        "scoring": config.scoring_sha256,
        "verifier_toolset": config.verifier_toolset_sha256,
    }
    for name, digest in digests.items():
        optional = name == "verifier_toolset" and digest == ""
        if not optional and not _SHA.fullmatch(digest):
            raise ValueError(f"judge {name} digest {digest!r} is not 64 lower-case hex characters")
    names = [name for name, _ in config.budgets]
    if not all(names) or len(set(names)) != len(names):
        raise ValueError(f"judge budget names {names!r}: each one non-empty and named once")
    for name, value in config.budgets:
        if type(value) is not int:
            raise ValueError(f"judge budget {name}: {value!r} is not an int")
    if not all(config.models):
        raise ValueError(f"judge models {config.models!r}: a model name is empty")
    doc = {
        "v": 1,
        "models": list(config.models),
        "budgets": sorted([n, v] for n, v in config.budgets),
        **digests,
        "grounding_checker": config.grounding_checker,
    }
    return "jf1:" + sha256_value(doc)[:32]
