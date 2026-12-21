"""The keys a user erasure finds a Postgres row by when the row names people in several
columns: `person_keys`, '<org>/<name>' for each name, held in a text[] column with a GIN
index, which cannot lead with the org, so each key carries it. Pure."""

from __future__ import annotations

from collections.abc import Iterable


def person_keys(org: str, names: Iterable[str]) -> list[str]:
    """'<org>/<name>' for each of `names` lower-cased, '' and '-' left out, each once and
    sorted: the keys a row holds of its names, and those a user erasure looks up of the
    user's spellings. Folded with Python's lower(), as the erasure folds a name:
    Postgres's lower() folds ASCII only under COLLATE "C"."""
    return sorted({f"{org}/{name.lower()}" for name in names if name not in ("", "-")})
