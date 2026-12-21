"""The read parity vectors: one call per read-only op of the surface census, and per read
of it above the viewer floor, in `sdk/testdata/read_parity/<op>.json`, which every SDK
sends through a fake server (`tests/unit/test_read_parity_sdk.py` and each SDK's own round
trip) and the live test sends over HTTP, MCP, `loom call` and the Python SDK
(`tests/integration/test_read_op_parity.py`).

A vector is `{op, request, answer, volatile}`, or `{op, request, refusal}` where the test
deployment cannot hold what the op reads, or where the op needs more than the viewer token
every leg reads with; `refusal` is `{status, code, why}` and `why` says what is missing.
Every request names the identity `IDENTITY`. `volatile` holds JSON pointers
to the fields a server clock or timer fills (a duration, the time an answer was computed),
never a content field.

Every leg compares the same way, in every language:
- answer: `normalized(returned, volatile) == normalized(answer, volatile)`; a typed output
  that writes a field the server left off with the field's declared default (the Rust
  client's) holds every member of the normalized answer with the same value instead;
- request: `normalized(unstamped(received, request)) == normalized(request)`;
- refusal: the client raises its error with the refusal's code and status, after a fake
  answered `refusal_body(refusal)` with that status.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
VECTORS_DIR = ROOT / "sdk" / "testdata" / "read_parity"

# The identity every request names; the live test puts its own org in place of `acme`.
IDENTITY = {"org": "acme", "namespace": "team", "agent": "parity"}

# What a client adds to a call that does not carry it: the identity the client was built
# with, and "-", the placeholder the server reads as no user, session or run.
STAMPS = {**IDENTITY, "user_id": "-", "session_id": "-", "run_id": "-"}


def vectors() -> dict[str, dict[str, Any]]:
    """Every vector by its file stem, in file name order."""
    return {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(VECTORS_DIR.glob("*.json"))
    }


def pointer(path: str) -> tuple[str, ...]:
    """The reference tokens of an RFC 6901 JSON pointer."""
    if not path.startswith("/"):
        raise ValueError(f"not a JSON pointer: {path!r}")
    return tuple(t.replace("~1", "/").replace("~0", "~") for t in path[1:].split("/"))


def resolves(value: Any, path: str) -> bool:
    """Whether `path` names a member of `value`."""
    for token in pointer(path):
        if isinstance(value, dict) and token in value:
            value = value[token]
        elif isinstance(value, list) and token.isdigit() and int(token) < len(value):
            value = value[int(token)]
        else:
            return False
    return True


def normalized(value: Any, volatile: Iterable[str] = ()) -> Any:
    """`value` without the members `volatile` points at and without every object key
    whose value is null, so a client that leaves a null field out answers the same."""
    dropped = {pointer(p) for p in volatile}

    def walk(v: Any, at: tuple[str, ...]) -> Any:
        if isinstance(v, dict):
            return {
                k: walk(x, (*at, k))
                for k, x in v.items()
                if x is not None and (*at, k) not in dropped
            }
        if isinstance(v, list):
            return [walk(x, (*at, str(i))) for i, x in enumerate(v)]
        return v

    return walk(value, ())


def unstamped(received: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """`received` without the keys its client stamped: a key of `STAMPS` the request does
    not carry, holding the stamp's value."""
    return {k: v for k, v in received.items() if k in request or k not in STAMPS or v != STAMPS[k]}


def refusal_body(refusal: dict[str, Any]) -> dict[str, Any]:
    """The error body a fake server answers a refusal vector with."""
    return {"detail": {"code": refusal["code"], "message": refusal["why"]}}
