"""Synthetic documents the search tests share.

The whole-identifier set: one needle, the texts that hold it as a whole identifier (in
any case, between parentheses, before a closing full stop, before a ':' and a space,
before a letter outside ASCII), and the decoys that hold it inside a longer identifier
(a digit after it, a letter before it, a '.' and a digit after it)."""

from __future__ import annotations

WHOLE_ID_NEEDLE = "x-ab-12"
WHOLE_ID_MATCH = (
    "ref x-ab-12 here",
    "REF X-AB-12 HERE",
    "see (x-ab-12) now",
    "ends x-ab-12.",
    "ref x-ab-12: next",
    "ref x-ab-12é here",
)
WHOLE_ID_DECOY = ("ref x-ab-123 here", "ref xx-ab-12 here", "ref x-ab-12.5 here")
