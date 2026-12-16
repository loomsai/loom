"""Whether readers are served a memory row's head revision as accepted.

A head is accepted when it awaits no review, its status is one a search serves, and a
live shared copy promoted from it under the same key holds its text. A copy promoted
under another key is not found and not compared: nothing scans `loom.shared`.
`shared_revision` is the revision readers are served of a key's shared copy.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from server.core.hashing import served_content_sha256
from server.memory.domain.promotion_source import promotion_source
from server.memory.domain.proposal_review import pending_review
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import shared as shared_repo

if TYPE_CHECKING:
    from server.memory.app.handlers import ReadableRow


async def refusal(org: str, namespace: str, head: ReadableRow, memory_key: str) -> str:
    """Why `head`, the row `readable_version` found at `memory_key`, is not served as
    accepted: '' when it is, `not_accepted` when it awaits review or its status is not
    served, `awaits_promotion` when the shared copy promoted from it holds other text.
    A shared copy that cannot be read or decoded raises: it never counts as agreement."""
    if pending_review(head) or head.status not in SERVED_STATUSES:
        return "not_accepted"
    copy = await shared_repo.fetch_shared(org, namespace, memory_key, strong=True)
    if copy is None or copy["tombstoned_at"] is not None:
        return ""
    source = promotion_source(org, namespace, head.agent, head.user_id, head.session_id, memory_key)
    if source not in copy["promoted_from"]:
        return ""
    # By text: both hashes are the one `memory.get` serves for a decoded value.
    if served_content_sha256(json.loads(copy["value"])) != head.content_sha256:
        return "awaits_promotion"
    return ""


async def shared_revision(org: str, namespace: str, memory_key: str) -> int | None:
    """The version of the namespace's live shared copy at `memory_key`, read with every
    acknowledged write; None when the shared layer holds no copy there or it was demoted."""
    copy = await shared_repo.fetch_shared(org, namespace, memory_key, strong=True)
    if copy is None or copy["tombstoned_at"] is not None:
        return None
    return int(copy["version"])
