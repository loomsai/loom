"""Check digits: Luhn (card numbers), ISO 7064 MOD 97-10 (IBANs) and MOD 11 (ISBN-10).

One copy for every reader: the sensitivity scan (`server/memory/domain/sensitivity.py`)
and the reference rules' checksum validators
(`server/knowledge/domain/reference_rules.py`). Pure; a value of the wrong shape fails.
"""

from __future__ import annotations


def luhn(digits: str) -> bool:
    """At least two ASCII digits whose Luhn sum is divisible by 10."""
    if len(digits) < 2 or not (digits.isascii() and digits.isdigit()):
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def mod97(value: str) -> bool:
    """ISO 7064 MOD 97-10 over at least five ASCII letters and digits: the first four
    moved to the end, letters as 10-35, remainder 1."""
    if len(value) < 5 or not (value.isascii() and value.isalnum()):
        return False
    rest = 0
    for ch in value[4:] + value[:4]:
        d = int(ch, 36)
        rest = (rest * (100 if d > 9 else 10) + d) % 97
    return rest == 1


def mod11(value: str) -> bool:
    """At least two ASCII digits, the last of which may be `X` for 10, weighted n down
    to 1 and summing to a multiple of 11."""
    n = len(value)
    if n < 2 or not value.isascii():
        return False
    total = 0
    for i, ch in enumerate(value):
        if ch.isdigit():
            d = ord(ch) - 48
        elif ch in "Xx" and i == n - 1:
            d = 10
        else:
            return False
        total += (n - i) * d
    return total % 11 == 0
