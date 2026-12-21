"""Who asked for a removal: the requester a privacy removal records beside its reason
(docs/architecture/source-governance.md). Pure: no I/O.

A requester is an email address or a Loom principal, never free text, so a user erasure
finds every row that names the user and blanks it."""

from __future__ import annotations

import re
from typing import Final

from server.core.errors import BadConfigError
from server.erasure.domain.person_hash import person_hash

MAX_REQUESTER: Final = 320  # not a setting: the wire contract, an address's longest form
# The refusal of any other requester; it quotes none of the text it refuses.
REQUESTER_REFUSED: Final = "a requester is an email address or a Loom principal (user:<id>)"
_EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s.]{1,63}(\.[^@\s.]{1,63})+")
_PRINCIPAL = re.compile(r"(human|process|user):\S{1,256}", re.IGNORECASE)


def requester_of(given: str, caller: str) -> str:
    """The requester to store: `given` stripped, an email address or a principal (`human:`,
    `process:`, `user:`), else `caller` when `given` is empty; case-folded, as a user
    erasure spells the user (`steps_ledgers.requester_forms`). Any other text is refused
    with the 422 every op that records a requester answers, BadConfigError with reason
    `requester_invalid`, so a client branches on one code."""
    text = given.strip()
    if not text:
        return caller.casefold()
    if len(text) <= MAX_REQUESTER and (_EMAIL.fullmatch(text) or _PRINCIPAL.fullmatch(text)):
        return text.casefold()
    raise BadConfigError(REQUESTER_REFUSED, reason="requester_invalid")


def audit_requester(org: str, given: str) -> dict[str, str]:
    """How an audit row names the requester a call sent: a principal as stored (case-folded),
    an email address only as its org-salted person hash (`person_hash`, as an erasure's
    audit row holds a person), which the audit log holds in place of other text. {} when
    none was sent, since the caller asked and the row's actor names them, and for a refused
    requester, whose call wrote nothing."""
    try:
        requester = requester_of(given, "")
    except BadConfigError:
        return {}
    if not requester:
        return {}
    if _EMAIL.fullmatch(requester):
        return {"requester_person_sha256": person_hash(org, "email", requester)}
    return {"requester": requester}
