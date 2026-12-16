"""The hash that binds a previewed consolidation cluster to the write that applies it.

`memory.consolidate` with `dry_run` answers one hash a cluster; `memory.consolidate_apply`
recomputes it from the request and writes only when the two agree. The hash covers the
identity the cluster was read under, each member's id, key and content hash, and the
summary's key and text, so a request changed in any of them, or sent for another
namespace, agent or user, does not verify. It is keyed: a caller cannot compute one for
a text the merge model did not write.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterable

_LABEL = "loom.consolidate-cluster"


def cluster_hash(
    key: bytes,
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    members: Iterable[tuple[str, str, str]],
    canonical_key: str,
    canonical_value: str,
) -> str:
    """64 hex digits over the cluster. Each member is `(memory_id, memory_key,
    content_sha256)`; they are sorted, so the order they are sent in does not matter."""
    payload = json.dumps(
        [
            _LABEL,
            org,
            namespace,
            agent,
            user_id,
            sorted(list(m) for m in members),
            canonical_key,
            canonical_value,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()
