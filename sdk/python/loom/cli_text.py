"""Words the SDK's CLI commands print for values the server stores as identifiers."""

from __future__ import annotations


def actor_text(actor: str) -> str:
    """How a CLI line names an actor or a requester: `human:<subject>` as the subject
    ("ana@acme.com"), `process:<subject>` as "<subject> (process)", `person:<hash>` (an
    erasure requester who is the erased person, stored hashed) as "the person (hashed)",
    and anything else, `<erased>` and '' included, as is."""
    kind, sep, rest = actor.partition(":")
    if not sep:
        return actor
    if kind == "human":
        return rest
    if kind == "process":
        return f"{rest} (process)"
    if kind == "person":
        return "the person (hashed)"
    return actor
