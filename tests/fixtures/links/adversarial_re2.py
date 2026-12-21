"""1 MiB inputs and stress patterns for the reference rules' linear-time check.

Each input is exactly `SIZE` characters. `PATTERNS` are the classic catastrophic cases
of a backtracking engine; under RE2 each runs in time linear in the input.
`DFA_PATTERNS` stress RE2's DFA: counted repetition near the program bound, and
`a[ab]{20}`, which over `random_ab` matches about every 22 characters, so the scan budget
stops it long before the DFA's states fill. `DFA_FALLBACK` never matches there: its DFA
needs a state for each run of the last 21 characters, more than its memory bound holds,
so RE2 reads the whole input on its NFA. `NEGATIVE_PATTERNS` and `NEGATION_TERMS` fill a
rule's exclusions to their bounds: 16 negative patterns whose alternation sits near the
program bound, and 32 negation terms of 32 characters.
"""

from __future__ import annotations

import functools
import random

SIZE = 1 << 20

PATTERNS = (r"(a+)+$", r"(a|a)*b", r"(.*a){20}", r"(?:a?){30}a{30}")
DFA_PATTERNS = (r"[a-z]{1,1000}[0-9]{1,1000}", r"a[ab]{20}")
DFA_FALLBACK = r"a[ab]{20}X"
NEGATIVE_PATTERNS = tuple(rf"\b(?:skip|hold){i}[-_ ][a-z0-9]{{1,28}}\b" for i in range(16))
NEGATION_TERMS = tuple(
    f"{word}{i:02d}".ljust(32, "x") for i, word in enumerate(("never", "jamais", "ningún") * 11)
)[:32]


def _repeat(unit: str) -> str:
    return (unit * (SIZE // len(unit) + 1))[:SIZE]


@functools.cache
def inputs() -> dict[str, str]:
    return {
        "one_letter": "a" * SIZE,
        "bare_numbers": _repeat("#1 "),
        "fences": _repeat("```\n"),
        "quoted_numbers": _repeat("> #1\n"),
        # Comments past the comment scan's bound, each opened beside an inline code span.
        "comments": _repeat("<!-- #1 --> `<!--` #2 "),
        # One line with no newline, dense with every default form: a window that looks
        # back for the line start must stop at its bound.
        "one_line": _repeat(
            "Fixes https://github.com/acme/widgets/issues/3 and acme/widgets#4 after "
            "acme/widgets@0123456789abcdef0123456789abcdef01234567 "
        ),
        "long_number": "closes " + "9" * (SIZE - 7),
        "open_groups": _repeat("(((("),
        # Two-, three- and four-byte characters, a combining mark and right-to-left text.
        "mixed_unicode": _repeat("Ünïcödé 漢字 🙂 café עברית Closes #12 ✓\n"),
        # Random letters from a two-letter alphabet: a new DFA state at almost every byte.
        "random_ab": "".join(random.Random(7).choices("ab", k=SIZE)),
    }
