"""The digests a live leg is named by, so audit rows, receipts and logs carry no value.

An operation call is named by its operation id and parameters, an ad hoc statement by
its text with whitespace collapsed, the caller a statement runs for by a keyed tag of its
principal set, and a spec by its canonical JSON, which an admin approves.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def op_digest(operation_id: str, params: Mapping[str, Any]) -> str:
    """The digest of one call of `operation_id` with `params`, whatever their key order."""
    return _sha256(f"{operation_id}\x1f{_canonical(params)}")


def params_digest(params: Mapping[str, Any]) -> str:
    """The digest of a call's parameters, whatever their key order."""
    return _sha256(_canonical(params))


def spec_digest(canonical_spec: Mapping[str, Any]) -> str:
    """The digest of a spec's canonical form (`spec.canonical`), whatever its key order."""
    return _sha256(_canonical(canonical_spec))


def statement_digest(text: str) -> str:
    """The digest of a statement, its whitespace collapsed."""
    return _sha256(" ".join(text.split()))


def principal_tag(principal: str, *, secret: str) -> str:
    """The tag a statement on another ClickHouse carries for the principal set it runs for
    (its quota key): 16 hex of an HMAC under a key derived from `secret`, so the target
    can count callers apart and learns nothing of who they are. Every caller passes
    `settings.jwt_secret`."""
    key = hmac.new(secret.encode(), b"live-principal", hashlib.sha256).digest()
    return hmac.new(key, principal.encode(), hashlib.sha256).hexdigest()[:16]
