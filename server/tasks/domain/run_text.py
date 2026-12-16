"""The server-side cleaning of what a run reports: its texts (what it is doing, its last
action) and its names (branch, task id, repository name) are an agent's untrusted text,
bounded on the wire and cleaned again here before they are stored."""

from __future__ import annotations

import re

from server.memory.domain.sensitivity import mask_high

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean(text: str, limit: int) -> str:
    """Control characters dropped, credential-shaped spans masked (`mask_high`), then cut to
    `limit` characters: masked before the cut, so a cut never leaves half a credential."""
    return mask_high(_CONTROL.sub("", text or ""))[:limit]
