"""The one rule for contact-shaped text, shared by every plane that keeps a contact out of
what it stores in clear: an entity address (`server.knowledge.domain.addresses`) refuses a
key that holds one, and the person keep-out list reads the email addresses a text names
with it (`server.erasure.domain.keep_out`).

Pure: no I/O.
"""

from __future__ import annotations

import re
from typing import Final

# An email address anywhere in the text: deliberately broad, so a value that only looks
# like one is still refused. A local part, `@`, and a domain with at least one dot.
CONTACT_RE: Final = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def contains_contact(text: str) -> bool:
    """Whether `text` holds a contact anywhere, a bracketed one (`<ada@example.com>`) too."""
    return CONTACT_RE.search(text) is not None
