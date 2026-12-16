"""`expression_value`: a GitHub Actions `${{ }}` expression worked out as Python,
for the tests that check which workflow jobs and modes run."""

from __future__ import annotations

import re


def expression_value(expression: str, context: dict[str, object]) -> object:
    """The expression's value, worked out as Python: `&&`, `||`, `!`, `==`/`!=` on
    strings, the contexts as lookups. `&&` and `||` answer one of their operands, as
    on GitHub.

    It covers the operators the workflows here use, the way they use them. It
    differs from GitHub elsewhere: GitHub's `!` binds tighter than `==` and
    Python's `not` looser, and GitHub's `==` is loose (`null == ''` is true,
    strings compare without case) where Python's is strict. `cancelled()` reads as
    false; no other status function is supported."""
    text = expression.strip()
    if text.startswith("${{"):
        text = text[3:].removesuffix("}}")
    text = re.sub(
        r"\bneeds\.([\w-]+)\.(result|outputs\.\w+)",
        lambda m: f"N({m.group(1)!r}, {m.group(2)!r})",
        text,
    )
    text = re.sub(r"\b(inputs|github)\.([\w]+)", lambda m: f"C({m.group(0)!r})", text)
    text = text.replace("cancelled()", "False").replace("&&", " and ").replace("||", " or ")
    text = re.sub(r"!(?!=)", " not ", text)
    # eval of our own workflow file's expressions, rewritten to Python above.
    return eval(text, {"N": context["N"], "C": context["C"]})
