"""A stored memory row's content, plain or sealed under its memory's content key
(storage-authority.md, "Content keys").

Under the Postgres authority a row (a head's `row`, a revision's, a journal payload's) may
hold its content sealed: the fields a redaction clears (`CONTENT_FIELDS`) out of the row,
their JSON as AES-256-GCM ciphertext in `enc`, and `value_len`, the length the head
filters read in SQL, in their place. The key is the memory's in its namespace, a row of
`loom.content_keys` a reader selects beside the row (`key_sql`, as `content_key`). Every
reader opens a row with `open_row`, which refuses a sealed row read without its key.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# The fields a redaction clears (`pg_memory._SCRUB_VALUES`): what a sealed row seals.
CONTENT_FIELDS = ("value", "value_json", "evidence", "rejection_reason", "entities", "concepts")
# A sealed row's ciphertext, and the plain length of its value beside it.
SEALED = "enc"
VALUE_LEN = "value_len"
_NONCE_BYTES = 12


def key_sql(alias: str) -> str:
    """The content key of the stored row aliased `alias` (its org, namespace and
    memory_id), selected beside the row as `content_key`; NULL when it has none."""
    return (
        "(SELECT ck.key FROM loom.content_keys ck WHERE ck.org = "
        f"{alias}.org AND ck.namespace = {alias}.namespace AND ck.key_id = {alias}.memory_id)"
    )


def fields_sql(alias: str, fields: tuple[str, ...]) -> str:
    """`fields` of the stored row `{alias}.row`, with its ciphertext when it is sealed, as
    one JSON object for `open_row`: a field the row does not hold is left out."""
    pairs = ", ".join(f"'{f}', {alias}.row->'{f}'" for f in (*fields, SEALED))
    return f"jsonb_strip_nulls(jsonb_build_object({pairs}))"


def value_len(row: Mapping[str, Any]) -> int:
    """The length the head filters compare with `max_value_chars`: the longer of the
    stored `value` and `value_json`, in characters, as Postgres's `length` counts them."""
    return max(len(row.get("value") or ""), len(row.get("value_json") or "{}"))


def seal_row(row: Mapping[str, Any], key: bytes) -> dict[str, Any]:
    """`row` with its content sealed under `key`, its memory's content key."""
    content = {f: row[f] for f in CONTENT_FIELDS if f in row}
    nonce = os.urandom(_NONCE_BYTES)
    sealed = AESGCM(key).encrypt(nonce, json.dumps(content).encode(), None)
    out = {c: v for c, v in row.items() if c not in CONTENT_FIELDS}
    out[SEALED] = base64.b64encode(nonce + sealed).decode()
    out[VALUE_LEN] = value_len(row)
    return out


def open_row(row: Mapping[str, Any], key: bytes | None) -> dict[str, Any]:
    """`row` with its content in place: a sealed row opened with `key`, its memory's
    content key, and a plain row as stored."""
    out = dict(row)
    sealed = out.pop(SEALED, None)
    if sealed is None:
        return out
    if key is None:
        # A key goes only with its memory's last row: the statement did not select it, or
        # read it on a snapshot older than the row (a row lock that waited on a commit).
        raise RuntimeError("a sealed memory row was read without its content key")
    out.pop(VALUE_LEN, None)
    blob = base64.b64decode(sealed)
    nonce, sealed_content = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
    out.update(json.loads(AESGCM(key).decrypt(nonce, sealed_content, None)))
    return out
