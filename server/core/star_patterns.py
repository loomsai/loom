"""Exact values and trailing-star prefix patterns: the orgs an end-user issuer signs for,
and the claim conditions of a workload trust or an end-user issuer."""

from __future__ import annotations


def matches(pattern: str, value: str) -> bool:
    """Match one literal value; only the pattern's trailing star has special meaning."""
    return value.startswith(pattern[:-1]) if pattern.endswith("*") else value == pattern


def overlap(a: str, b: str) -> bool:
    """Whether two exact values or prefix patterns can match the same value."""
    if a.endswith("*") and b.endswith("*"):
        return a[:-1].startswith(b[:-1]) or b[:-1].startswith(a[:-1])
    if a.endswith("*"):
        return matches(a, b)
    if b.endswith("*"):
        return matches(b, a)
    return a == b
