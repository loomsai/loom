"""Rank measures of one replayed query: the baseline's expected documents E against
Loom's ranked documents L, both lists of addresses in rank order."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from loom.parity.thresholds import RBO_P


def recall_at_k(expected: Sequence[str], got: Sequence[str], k: int) -> float | None:
    """|E_k ∩ L_k| / |E_k|; None when E_k is empty."""
    e = expected[:k]
    if not e:
        return None
    return len(set(e) & set(got[:k])) / len(e)


def overlap_at_k(expected: Sequence[str], got: Sequence[str], k: int) -> float | None:
    """|E_k ∩ L[:|E_k|]| / |E_k|: agreement at the baseline's own depth; None when E_k is
    empty."""
    e = expected[:k]
    if not e:
        return None
    return len(set(e) & set(got[: len(e)])) / len(e)


def rbo(a: Sequence[str], b: Sequence[str], p: float = RBO_P) -> float | None:
    """Extrapolated rank-biased overlap of two lists of uneven length: with X_d the overlap
    of the two lists' first d entries, s and l the shorter and longer lengths,
    (1 - p) / p * (sum over d <= l of X_d / d * p^d + sum over s < d <= l of
    X_s * (d - s) / (s * d) * p^d) + ((X_l - X_s) / l + X_s / s) * p^l. None when `a` is
    empty, 0.0 when `b` is."""
    if not a:
        return None
    if not b:
        return 0.0
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    s, n = len(short), len(long)

    def overlap(d: int) -> int:
        return len(set(short[: min(d, s)]) & set(long[:d]))

    x_s, x_n = overlap(s), overlap(n)
    total = sum(overlap(d) / d * p**d for d in range(1, n + 1))
    total += sum(x_s * (d - s) / (s * d) * p**d for d in range(s + 1, n + 1))
    return (1 - p) / p * total + ((x_n - x_s) / n + x_s / s) * p**n


def mean(values: Iterable[float | None]) -> float | None:
    """The mean of the values that are not None; None when every value is."""
    kept = [v for v in values if v is not None]
    return sum(kept) / len(kept) if kept else None


def rounded(x: float | None) -> float | None:
    """`x` to the 4 places the report prints."""
    return None if x is None else round(x, 4)
