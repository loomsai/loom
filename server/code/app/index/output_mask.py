"""The spellings of a secret a repository job could print, and their masking.

A job that holds a secret in its environment can print it as it is, URL- or
form-encoded, or base64-encoded: alone, or inside a Basic pair whose user is not
known. `spellings` covers those forms; `sandbox.run_job` replaces each with a mask
before a caller logs or records the output, or withholds the output whole when a
value is too short for them to cover (`maskable`). The tiers' failure classification
reads the output as printed (`Unmasked`), so a value that spells part of a tool's words
cannot change what a failure is classified as.
"""

from __future__ import annotations

import base64
import bisect
import os
from collections.abc import Sequence
from typing import NoReturn
from urllib.parse import quote, quote_plus

from server.code.domain.index import tier_health

# The shortest base64 run `spellings` gives. Inside longer base64 text a secret of one
# or two bytes decides at most two characters, which any base64 text holds; from
# three bytes on, every offset gives a run of three or more.
_MIN_BASE64_CHARS = 3
# The fewest bytes a secret needs for `spellings` to cover each of its copies.
_MIN_MASKABLE_BYTES = 3


def spellings(secret: str, *, user: str = "") -> tuple[bytes, ...]:
    """The spellings of `secret` a child could print: as the environment holds it
    (`os.fsencode`, so a value that is not UTF-8 is its own bytes), percent-encoded
    whole, form-encoded, and base64 in the standard and URL-safe alphabets. A base64
    copy inside longer encoded text, such as a Basic pair, shares its first and last
    characters with the bytes around it, so for each of the three offsets a byte can
    have in a base64 group the spelling is the run of characters that only the secret
    determines; a secret of one or two bytes has no such run, so in longer base64
    text it is masked only as its own whole encoding. With `user`, also the whole
    Basic pair `user:secret`. Longest first."""
    raw = os.fsencode(secret)
    if not raw:
        return ()
    forms = {raw, quote(raw, safe="").encode(), quote_plus(raw).encode()}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        forms.add(encode(raw))
        if user:
            forms.add(encode(os.fsencode(user) + b":" + raw))
        for offset in range(3):
            run = encode(bytes(offset) + raw)[(offset * 8 + 5) // 6 : (offset + len(raw)) * 8 // 6]
            if len(run) >= _MIN_BASE64_CHARS:
                forms.add(run)
    return tuple(sorted(forms, key=len, reverse=True))


def maskable(secret: str) -> bool:
    """Whether `spellings` covers every copy of `secret` a job can print. Not for a
    secret of one or two bytes: inside longer base64 text, such as a Basic pair whose
    user is not known, it decides at most two characters, which any base64 text holds,
    so no mask finds it there."""
    return not 0 < len(os.fsencode(secret)) < _MIN_MASKABLE_BYTES


def spans(output: bytes, secrets: Sequence[bytes]) -> list[tuple[int, int]]:
    """Where `secrets` are in `output`, as sorted (begin, end) spans: every copy found
    in `output` as printed, overlapping ones included, and copies that overlap or touch
    merged into one span. Spans never overlap or touch each other."""
    found: list[tuple[int, int]] = []
    for secret in {s for s in secrets if s}:
        at = output.find(secret)
        while at >= 0:
            # A run of copies is one span as found, not one per copy: sorting millions of
            # spans is one call that holds the GIL, so the event loop stalls (`run_job`).
            begin, stop = at, at + len(secret)
            at = output.find(secret, at + 1)
            while 0 <= at <= stop:
                stop = at + len(secret)
                at = output.find(secret, at + 1)
            found.append((begin, stop))
    found.sort()
    merged: list[tuple[int, int]] = []
    for at, stop in found:
        if merged and at <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], stop))
        else:
            merged.append((at, stop))
    return merged


def _apply(output: bytes, where: Sequence[tuple[int, int]], mask: bytes) -> bytes:
    """`output` with each of the spans `where` replaced by `mask`."""
    pieces: list[bytes] = []
    kept = 0
    for at, stop in where:
        pieces += (output[kept:at], mask)
        kept = stop
    pieces.append(output[kept:])
    return b"".join(pieces)


def redact(output: bytes, secrets: Sequence[bytes], mask: bytes) -> bytes:
    """`output` with every spelling in `secrets` replaced by `mask`, each span `spans`
    finds as one mask: a short secret never matches inside another copy or breaks the
    match of a longer one, and two overlapping copies leave no part of either. It runs
    once on the output as printed: a second pass would mask inside the masks when a
    secret occurs in `mask` itself (an `e` in `<forwarded-value>`)."""
    return _apply(output, spans(output, secrets), mask)


class Unmasked:
    """A job's stdout as it printed it, before `sandbox.run_job` masked the values the
    job carries (`forwarded`). The tiers' failure classification reads it in process,
    so a value that spells part of a tool's words (`go`, `t`) cannot hide a failed
    module or change a failure's kind. It gives out only a kind or text masked as the
    job's output is (or withheld whole, as `run_job` withholds it): it has no text,
    bytes, copy or pickle of what it holds, so a log line, a record, an exception or a
    reply that is handed it gets none of it."""

    __slots__ = ("__mask", "__printed", "__spans", "__starts", "__withheld")

    def __init__(
        self,
        printed: bytes,
        where: Sequence[tuple[int, int]] = (),
        mask: bytes = b"",
        *,
        withheld: bytes = b"",
    ) -> None:
        """`printed` with the spans `where` (from `spans`) masked as `mask`; with
        `withheld`, given out only as that text, whole and for each module line."""
        self.__printed = printed
        self.__spans = tuple(where)
        self.__starts = [at for at, _ in self.__spans]
        self.__mask = mask
        self.__withheld = withheld

    @classmethod
    def masking(cls, printed: bytes, secrets: Sequence[bytes], mask: bytes) -> Unmasked:
        """`printed`, whose copies of `secrets` are masked as `mask`."""
        return cls(printed, spans(printed, secrets), mask)

    def __repr__(self) -> str:
        return "<job output as printed: withheld>"

    def __reduce_ex__(self, protocol: object) -> NoReturn:
        raise TypeError("a job's unmasked output is never copied, pickled or kept")

    def __reduce__(self) -> NoReturn:
        raise TypeError("a job's unmasked output is never copied, pickled or kept")

    def __getstate__(self) -> NoReturn:
        raise TypeError("a job's unmasked output is never copied, pickled or kept")

    def __setstate__(self, state: object) -> NoReturn:
        raise TypeError("a job's unmasked output is never copied, pickled or kept")

    def __copy__(self) -> NoReturn:
        raise TypeError("a job's unmasked output is never copied, pickled or kept")

    def __deepcopy__(self, memo: object) -> NoReturn:
        raise TypeError("a job's unmasked output is never copied, pickled or kept")

    def masked(self) -> bytes:
        """The whole output, masked: what `JobResult.stdout` holds."""
        if self.__withheld:
            return self.__withheld
        return _apply(self.__printed, self.__spans, self.__mask)

    def kind(self, head: str, *, chars: int, without_module_lines: bool = False) -> str:
        """The tier-health kind of a failure whose error is `head` and the last `chars`
        characters of the output, read as printed (`tier_health.classify`, after the
        record's own redaction); with `without_module_lines`, of the output without the
        Go harness's module lines, as `without_module_failures` gives it."""
        text = self.__printed.decode("utf-8", "replace")
        if without_module_lines:
            text = tier_health.without_module_failures(text)
        return tier_health.classify(tier_health.redact(head + text[-chars:]))

    def module_failures(self) -> tuple[list[str], list[str]]:
        """The Go harness's module lines without `skip `, split as `split_module_failures`
        splits them (the modules that fail the tier, and those whose dependency cannot
        be fetched from here), each picked and split by the line as printed and given
        masked: a mask that spans the line's edge is given whole."""
        broken: list[str] = []
        unreachable: list[str] = []
        end = 0
        for line in self.__printed.splitlines(keepends=True):
            begin, end = end, end + len(line)
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            if tier_health.is_module_line(text):
                shown = self.__shown(begin + 5, begin + len(line.rstrip(b"\r\n")))
                split = unreachable if tier_health.dependency_unavailable(text[5:]) else broken
                split.append(shown)
        return sorted(broken), sorted(unreachable)

    def module_dirs(self) -> tuple[list[str], list[str]]:
        """The module dirs of `module_failures`, as the harness printed them and in the
        same split: for the retry map, which says which module runs again. A dir is a
        path of the indexed checkout, which the index holds anyway; the map is never
        shown, and what is shown or stored as text stays masked."""
        broken: list[str] = []
        unreachable: list[str] = []
        for line in self.__printed.splitlines():
            text = line.decode("utf-8", "replace")
            if tier_health.is_module_line(text):
                split = unreachable if tier_health.dependency_unavailable(text[5:]) else broken
                split.append(tier_health.failed_dir(text[5:]))
        return sorted(broken), sorted(unreachable)

    def __shown(self, begin: int, end: int) -> str:
        """Bytes `begin` to `end` of the output, masked, widened to the whole of each
        span they cut."""
        if self.__withheld:
            return self.__withheld.decode("utf-8", "replace")
        first = max(bisect.bisect_right(self.__starts, begin) - 1, 0)
        last = bisect.bisect_left(self.__starts, end)
        cut = [(at, stop) for at, stop in self.__spans[first:last] if stop > begin]
        if cut:
            begin, end = min(begin, cut[0][0]), max(end, cut[-1][1])
        inside = [(at - begin, stop - begin) for at, stop in cut]
        return _apply(self.__printed[begin:end], inside, self.__mask).decode("utf-8", "replace")


__all__ = ["Unmasked", "maskable", "redact", "spans", "spellings"]
