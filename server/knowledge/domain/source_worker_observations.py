"""What a worker's report that a document is gone may retire, and the bounded decoding of
one uploaded document. Pure: no I/O.

Only positive evidence retires a copy. `gone` and `denied` are the upstream's own answer
about one document, so the worker's assertion is enough. `absent` is an inference from a
listing, so it counts only when the listing was the whole source: a `full` turn of a
`listed` source whose commit declares the listing `complete`, without an error, and
counts at least one listed document. A timeout, a partial listing and an empty listing
retire nothing.

A whole listing that lacks a large share of the source's copies is more often a broken
upstream, a moved root or a narrowed permission than that many deletions, so a turn
whose absent total is over a share of the copies retires none of them
(`absent_over_share`) until a person accepts the loss.
"""

from __future__ import annotations

import base64
import binascii
import math
import unicodedata
import zlib

# The kind of observation that is an inference from a listing, not the upstream's own
# answer about one document.
ABSENT = "absent"
# A source of fewer copies is not held: one removal is already a large share of it.
ABSENT_GUARD_MIN_COPIES = 20  # not a setting: the floor of the share rule

MAX_TITLE_CHARS = 512  # not a setting: the put op's wire contract
# The longest payload a put parses: twice the text a copy may have, so a text over that
# bound is answered `too_large` and a gzip payload of a text at the bound still fits.
MAX_PAYLOAD_CHARS = 8_000_000  # not a setting: the put op's wire contract
# A page of `stored` stops at this many bytes of items.
MAX_STORED_PAGE_BYTES = 1_000_000  # not a setting: the stored op's wire contract
MIME_TYPES = {"text/plain": "text", "text/markdown": "markdown"}
MAX_TAGS = 32  # not a setting: the put op's wire contract
MAX_TAG_CHARS = 64  # not a setting: the put op's wire contract
# What starts the three tags that mark a copy as its source's.
RESERVED_TAG_PREFIXES = ("source:", "source-id:", "source-kind:")


class PayloadRefused(ValueError):
    """An upload's payload is not what its encoding declares. `rule` names the rule the
    payload broke, never a byte of the payload."""

    def __init__(self, rule: str) -> None:
        super().__init__(rule)
        self.rule = rule


class PayloadTooLarge(Exception):
    """An upload's text is over the bound a copy may have."""


def absent_refusal(
    kinds: list[str], *, full: bool, selection: str, listing: str, error: str, listed: int
) -> str:
    """Why a commit that reports `kinds` is refused whole, '' when it is not: an
    `absent` observation outside a full, complete, non-empty listing of a `listed`
    source."""
    if ABSENT not in kinds:
        return ""
    if selection != "listed":
        return "observations: `absent` is accepted only for a `listed` source"
    if not full:
        return "observations: `absent` is accepted only in a `full` turn"
    if listing != "complete" or error:
        return "observations: `absent` is accepted only with `listing: complete` and no error"
    if listed <= 0:
        return "observations: `absent` is accepted only when `counts.listed` is above 0"
    return ""


def absent_over_share(total: int, *, copies: int, share_max: float) -> bool:
    """Whether a turn that finds `total` documents absent loses more of a source of
    `copies` copies than the share `share_max` allows. A total at exactly the share is
    inside it, a source under ABSENT_GUARD_MIN_COPIES copies is never over, and a share
    of 1 allows any total."""
    if share_max >= 1 or copies < ABSENT_GUARD_MIN_COPIES:
        return False
    # The product of a share and a count can fall just under the whole number it means
    # (0.29 * 100): the margin keeps a total at the share inside it.
    return total > math.floor(share_max * copies + 1e-9)


def inflate(payload: str, encoding: str, *, limit: int) -> str:
    """The text of an upload: `payload` itself (`identity`), or base64 of exactly one
    gzip member (`gzip`), inflated into at most `limit` + 1 bytes. PayloadTooLarge when
    the text is over `limit` bytes; PayloadRefused for bytes that are not base64, a
    stream that is cut, a second member or trailing bytes, and text that is not UTF-8."""
    if encoding != "gzip":
        try:
            size = len(payload.encode("utf-8"))
        except UnicodeEncodeError:
            raise PayloadRefused("payload: the text is not UTF-8") from None
        if size > limit:
            raise PayloadTooLarge
        return payload
    try:
        packed = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise PayloadRefused("payload: not base64") from None
    member = zlib.decompressobj(wbits=31)  # the gzip container, one member
    try:
        raw = member.decompress(packed, limit + 1)
    except zlib.error:
        raise PayloadRefused("payload: not a gzip stream") from None
    if len(raw) > limit:
        raise PayloadTooLarge
    if not member.eof or member.unconsumed_tail:
        raise PayloadRefused("payload: the gzip stream is cut")
    if member.unused_data:
        raise PayloadRefused("payload: bytes follow the gzip member")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PayloadRefused("payload: the text is not UTF-8") from None


def reserved_tag(tag: str) -> bool:
    """Whether a reader's tag reads as one of a copy's own three: it starts with a
    reserved prefix in any case, which is how a tag filter matches."""
    return tag.casefold().startswith(RESERVED_TAG_PREFIXES)


def clean_title(title: str) -> str:
    """A title as it is stored: each control character a space, MAX_TITLE_CHARS at
    most."""
    kept = "".join(" " if unicodedata.category(c) == "Cc" else c for c in title)
    return kept.strip()[:MAX_TITLE_CHARS]


__all__ = [
    "ABSENT",
    "ABSENT_GUARD_MIN_COPIES",
    "MAX_PAYLOAD_CHARS",
    "MAX_STORED_PAGE_BYTES",
    "MAX_TAGS",
    "MAX_TAG_CHARS",
    "MAX_TITLE_CHARS",
    "MIME_TYPES",
    "RESERVED_TAG_PREFIXES",
    "PayloadRefused",
    "PayloadTooLarge",
    "absent_over_share",
    "absent_refusal",
    "clean_title",
    "inflate",
    "reserved_tag",
]
