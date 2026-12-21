"""Characters that render as nothing, written where a person reads them as a visible
escape `⟨U+XXXX⟩`: what `loom docs diff` and `loom docs drafts` print in place of each in
a draft, its diff and its change note, with a banner counting those a draft adds. The
ranges are the server's rule (`server/core/invisible_chars.py`), generated into
`loom._invisible_ranges`."""

from __future__ import annotations

import re

from loom._invisible_ranges import RANGES

_INVISIBLE = re.compile("[" + "".join(f"\\U{a:08x}-\\U{b:08x}" for a, b in RANGES) + "]")


def escape(text: str) -> str:
    """`text` with each character that renders as nothing written as `⟨U+XXXX⟩` (at least
    four upper-case hex digits), the rest kept."""
    return _INVISIBLE.sub(lambda m: f"⟨U+{ord(m.group()):04X}⟩", text)


def strip(text: str) -> str:
    """`text` without the characters that render as nothing, wherever they stand."""
    return _INVISIBLE.sub("", text)


def count(text: str) -> int:
    """How many characters of `text` render as nothing."""
    return len(_INVISIBLE.findall(text))


def banner(published: str, draft: str) -> str:
    """The warning a person reads above Publish when the draft holds more characters that
    render as nothing than the published text; '' when it does not."""
    added = count(draft) - count(published)
    if added <= 0:
        return ""
    if added == 1:
        return "This draft adds 1 character that does not display"
    return f"This draft adds {added} characters that do not display"
