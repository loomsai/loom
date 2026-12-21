"""How many tokens an embedder counts in a text, the search for the longest text a count
fits, and the one explicit cut of a text to its limit. Pure: the embedders and the code
that sizes their inputs share it."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Final, Protocol

# Appended to a text cut short for embedding; the stored text keeps its whole content.
TRUNCATION_MARK: Final = "\n…[truncated for embedding]"

_PROBES: Final = 24  # not a setting: bounds the counts one cut makes


class TokenCounter(Protocol):
    """An embedder's own token count and the most tokens one input may hold."""

    model_name: str

    @property
    def max_input_tokens(self) -> int | None:
        """None only for an endpoint whose limit the deployment does not state."""
        ...

    def count_tokens(self, text: str) -> int: ...


def longest_fit(
    fits: Callable[[int], bool], good: int, bad: int, guess: int, *, probes: int | None = None
) -> int:
    """The largest k between `good` and `bad`, both exclusive, that `fits` proves, else
    `good`: `good` is taken to fit and `bad` not to. A probe at `guess`, a gallop away from
    it toward the side not yet known, then a bisection, with at most `probes` calls of
    `fits` when given. Counts are not monotone under subword merges, so the answer is one
    a count proved, never one inferred from its neighbours."""
    left = sys.maxsize if probes is None else probes

    def proves(k: int) -> bool:
        nonlocal left
        left -= 1
        return fits(k)

    k = min(max(guess, good + 1), bad - 1)
    if k <= good or left <= 0:
        return good
    step = max(1, (k - good) // 16)
    if proves(k):
        good = k
        while left and good < bad - 1:  # gallop up to the first one too long
            k = min(bad - 1, good + step)
            if not proves(k):
                bad = k
                break
            good, step = k, step * 2
    else:
        bad = k
        while left and bad - good > 1:  # gallop down to the first one that fits
            k = max(good + 1, bad - step)
            if proves(k):
                good = k
                break
            bad, step = k, step * 2
    while left and bad - good > 1:
        mid = (good + bad) // 2
        if proves(mid):
            good = mid
        else:
            bad = mid
    return good


def fit_text(text: str, counter: TokenCounter, limit: int | None) -> tuple[str, bool]:
    """`text`, or its longest head that holds TRUNCATION_MARK within `limit` tokens by
    `counter`, and whether it was cut. No limit: unchanged.

    The head is searched with at most `_PROBES` counts in all (`longest_fit`), from a
    first guess in proportion to the whole text's count."""
    if limit is None:
        return text, False
    n = counter.count_tokens(text)
    if n <= limit:
        return text, False
    best = longest_fit(
        lambda k: counter.count_tokens(text[:k] + TRUNCATION_MARK) <= limit,
        -1,
        len(text),
        len(text) * limit // n,
        probes=_PROBES - 1,
    )
    if best < 0:  # not even the mark fits: no setting allows a limit this small
        return "", True
    return text[:best] + TRUNCATION_MARK, True
