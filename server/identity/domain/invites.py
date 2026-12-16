"""An invitation to a namespace: a link that gives whoever opens it, once, a role there.

The link carries a random secret; Loom keeps only its SHA-256 (`invite_id`), so a row
read out of storage is not a working link. An invitation is open until it is
accepted, cancelled or `expires_at` passes; a state this build does not know is closed.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from server.core.datetimes import as_aware_utc


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def invite_id(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def link_path(org: str, namespace: str, secret: str) -> str:
    """The dashboard page that accepts it, Namespaces in your org. All of it is the
    fragment, which a browser never sends to a server or puts in a Referer."""
    return "/spaces#" + urlencode({"invite": secret, "org": org, "namespace": namespace})


@dataclass(frozen=True)
class Invite:
    org: str
    namespace: str
    invite_id: str
    email: str
    role: str
    created_by: str
    created_at: datetime
    expires_at: int
    state: str = "open"
    accepted_by: str = ""

    def is_open(self, now: int) -> bool:
        return self.state == "open" and now < self.expires_at

    def accepted(self, by: str) -> Invite:
        return replace(self, state="accepted", accepted_by=by)

    def cancelled(self) -> Invite:
        return replace(self, state="cancelled")

    def unclaimed(self) -> Invite:
        """Naming no accepter: one whose grant never landed, on a link closed meanwhile."""
        return replace(self, accepted_by="")

    def forgotten(self) -> Invite:
        """Its maker's name taken off, and closed if it was open."""
        state = "cancelled" if self.state == "open" else self.state
        return replace(self, created_by="", state=state)

    def row(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_row(cls, r: dict[str, Any]) -> Invite:
        return cls(
            org=str(r["org"]),
            namespace=str(r["namespace"]),
            invite_id=str(r["invite_id"]),
            email=str(r["email"]),
            role=str(r["role"]),
            created_by=str(r["created_by"]),
            created_at=as_aware_utc(r["created_at"]),
            expires_at=int(r["expires_at"]),
            state=str(r["state"]),
            accepted_by=str(r["accepted_by"]),
        )
